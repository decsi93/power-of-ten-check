#!/usr/bin/env node
/*
Check JavaScript and Apps Script against the adaptation of Holzmann's Power of Ten.

Usage:  node p10js.mjs PATH [PATH ...]      (files, or directories to search)

The rules were written for C. references/javascript.md and references/apps-script.md
say what each one means here. A folder is treated as an Apps Script project when it
holds appsscript.json or .gs files: its files then share one global scope.

Each finding is one line:  file:line: R<rule> VIOLATION|REVIEW  message
  VIOLATION  the code breaks the adapted rule
  REVIEW     the tool cannot decide; a person or Claude must read the code

Exit code: 0 no violations, 1 violations found, 2 bad usage or code not parsed.

This reads the syntax tree and never runs the code. It does not infer types, so an
empty report is not proof of compliance. Rule 10 (zero warnings) needs ESLint; only
comments that silence warnings are reported here. TypeScript is not supported.

Node 18+. The only dependency, the acorn parser, is in vendor/acorn (MIT licence).
*/

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as acorn from "./vendor/acorn/acorn.mjs";

const MAX_LINES = 60;        // Rule 4
const MIN_ASSERTS = 2.0;     // Rule 5, average per function
const MAX_CONDITIONALS = 2;  // Rule 8, environment branches
const MAX_CHAIN = 2;         // Rule 9, levels of property access

const EXTENSIONS = new Set([".js", ".mjs", ".cjs", ".gs"]);
const SKIP_DIRS = new Set([".git", "node_modules", "dist", "build", "coverage", ".next", "vendor"]);
const FUNCTIONS = new Set(["FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression"]);
const LOOPS = new Set(["ForStatement", "ForInStatement", "ForOfStatement", "WhileStatement", "DoWhileStatement"]);
const CONSTANT = /^_*[A-Z][A-Z0-9_]*$/;
const CHECK_CALL = /^_?(?:assert\w*|check|ensure|invariant|verify)_?$/;
const SILENCER = /^[\s*]*(eslint-disable[\w-]*|@ts-ignore|@ts-nocheck|@ts-expect-error|jshint\s+ignore)/;
const NOT_A_CHECK = /^assert\.(?:expect|async|step|fail)$/;     // test-plan helpers and forced failures
const GROWERS = new Set(["push", "unshift", "add", "set", "splice"]);
const RESIZERS = new Set([...GROWERS, "pop", "shift", "delete", "clear"]);
const IN_MEMORY = new Set(["keys", "values", "entries", "split", "slice", "filter", "map", "sort", "concat",
  "reverse", "flat", "flatMap", "matchAll", "toSorted", "toReversed", "from", "getOwnPropertyNames"]);
const PURE = new Set(["isArray", "isInteger", "isFinite", "isNaN", "isSafeInteger", "Number", "String", "Boolean",
  "includes", "startsWith", "endsWith", "test", "has", "hasOwn", "hasOwnProperty", "some", "every", "keys",
  "min", "max", "abs", "trim", "toLowerCase", "toUpperCase", "indexOf", "get", "now"]);
const HTTP = /^(?:fetch|axios|axios\.\w+|got|got\.\w+)$/;
const NATIVE = new Set(["Array", "Object", "String", "Number", "Function", "Date", "Promise", "Map", "Set", "RegExp"]);

// ---------------------------------------------------------------- tree helpers

function* children(node) {
  for (const [key, value] of Object.entries(node)) {
    if (key === "loc") continue;
    for (const item of Array.isArray(value) ? value : [value]) {
      if (item && typeof item.type === "string") yield item;
    }
  }
}

/** Every node below `root`, without going into nodes for which stop(node) is true. */
function* walk(root, stop = () => false) {
  const todo = [root];
  while (todo.length > 0) {
    const node = todo.pop();
    if (node !== root) yield node;
    if (node === root || !stop(node)) todo.push(...children(node));
  }
}

const isFunction = (node) => FUNCTIONS.has(node.type);
const line = (node) => node.loc.start.line;
const unwrap = (node) => (node && (node.type === "ChainExpression" || node.type === "AwaitExpression")
  ? unwrap(node.type === "ChainExpression" ? node.expression : node.argument) : node);

function propertyName(node) {
  if (node?.type !== "MemberExpression") return "";
  if (!node.computed && node.property.type === "Identifier") return node.property.name;
  return node.property.type === "Literal" ? String(node.property.value) : "";
}

/** "a.b.c" for a chain of plain names, else "". */
function dotted(input) {
  let node = unwrap(input);
  const parts = [];
  while (node?.type === "MemberExpression" && propertyName(node)) {
    parts.unshift(propertyName(node));
    node = unwrap(node.object);
  }
  if (node?.type === "ThisExpression") return ["this", ...parts].join(".");
  return node?.type === "Identifier" ? [node.name, ...parts].join(".") : "";
}

const lastName = (node) => dotted(node).split(".").pop();

function namesIn(node) {
  const names = new Set(node.type === "Identifier" ? [node.name] : []);
  for (const n of walk(node)) if (n.type === "Identifier") names.add(n.name);
  return names;
}

function patternNames(node) {
  if (!node) return [];
  switch (node.type) {
    case "Identifier": return [node.name];
    case "AssignmentPattern": return patternNames(node.left);
    case "RestElement": return patternNames(node.argument);
    case "ArrayPattern": return node.elements.flatMap(patternNames);
    case "ObjectPattern": return node.properties.flatMap((p) => patternNames(p.value ?? p));
    default: return [];
  }
}

/** Number, UPPER_CASE name, arithmetic on those, or Math.min() with such a limit. */
function isConstant(node) {
  switch (node?.type) {
    case "Literal": return typeof node.value === "number";
    case "Identifier": return CONSTANT.test(node.name);
    case "MemberExpression": return !node.computed && CONSTANT.test(propertyName(node));
    case "BinaryExpression": return isConstant(node.left) && isConstant(node.right);
    case "UnaryExpression": return isConstant(node.argument);
    case "CallExpression": return dotted(node.callee) === "Math.min" && node.arguments.some(isConstant);
    default: return false;
  }
}

const isTrue = (node) => !node || (node.type === "Literal" && Boolean(node.value));
const text = (file, node, max = 60) => file.source.slice(node.start, node.end).replace(/\s+/g, " ").slice(0, max);

// ---------------------------------------------------------------- files and functions

class Unit {
  /** A named function, or the top-level code of a file (node is the Program). */
  constructor(file, node, name, parent) {
    Object.assign(this, { file, node, name, parent, line: line(node), local: new Map(), declared: new Set() });
    this.isTop = node.type === "Program";
    this.params = this.isTop ? [] : node.params.flatMap(patternNames);
    this.params.forEach((p) => this.declared.add(p));
  }
}

class SourceFile {
  constructor(filename, project) {
    this.name = filename;
    this.project = project;       // shared state of an Apps Script project, or null
    this.source = fs.readFileSync(filename, "utf8");
    this.comments = [];
    this.tree = this.parse();
    this.units = [];
    this.inline = new Map();      // inline callback node -> the unit it belongs to
    this.imports = new Map();     // local name -> {from, name}
    this.exports = new Map();     // exported name -> unit
    this.classes = new Map();     // class or object name -> Map(method -> unit)
    this.top = new Unit(this, this.tree, "<top level>", null);
    this.collect(this.tree, this.top, null);
    this.readModuleLinks();
  }

  parse() {
    const options = (sourceType) => ({
      ecmaVersion: "latest", sourceType, locations: true, allowHashBang: true,
      allowReturnOutsideFunction: true, allowAwaitOutsideFunction: true,
      onComment: (block, value, start, end, from, to) => {
        this.comments.push({ text: value, line: from.line, end: to.line });
      },
    });
    const ext = path.extname(this.name);
    const first = ext === ".cjs" || this.project ? "script" : "module";
    try {
      return acorn.parse(this.source, options(first));
    } catch (error) {
      if (first === "script" || ext === ".mjs") throw error;
      this.comments = [];
      try {
        return acorn.parse(this.source, options("script"));
      } catch {
        throw error;
      }
    }
  }

  /** Find named functions and what each scope declares. Inline callbacks stay with their owner. */
  collect(root, unit, owner) {
    const todo = [...children(root)].map((node) => [node, null]);
    while (todo.length > 0) {
      const [node, hint] = todo.pop();
      if (node.type === "VariableDeclaration") {
        for (const d of node.declarations) patternNames(d.id).forEach((n) => unit.declared.add(n));
      } else if (node.type === "ClassDeclaration" && node.id) {
        unit.declared.add(node.id.name);
      }
      if (isFunction(node)) {
        const name = node.id?.name ?? hint?.name;
        if (!name || (!hint && node.type !== "FunctionDeclaration")) {
          this.inline.set(node, unit);
          node.params.flatMap(patternNames).forEach((n) => unit.declared.add(n));
          for (const child of children(node)) todo.push([child, null]);
          continue;
        }
        const label = hint?.group ? `${hint.group}.${name}` : name;
        const inner = new Unit(this, node, label, unit);
        inner.group = hint?.group ?? null;
        this.units.push(inner);
        if (hint?.group) {
          if (!this.classes.has(hint.group)) this.classes.set(hint.group, new Map());
          this.classes.get(hint.group).set(name, inner);
        } else {
          unit.local.set(name, inner);
          unit.declared.add(name);
        }
        this.collect(node, inner, hint?.group ?? owner);
        continue;
      }
      for (const child of children(node)) todo.push([child, this.hintFor(node, child, hint)]);
    }
  }

  /** Name for a function expression, from the place it is assigned to. */
  hintFor(node, child, hint) {
    if (node.type === "VariableDeclarator" && child === node.init && node.id.type === "Identifier") {
      return child.type === "ObjectExpression" ? { object: node.id.name } : { name: node.id.name };
    }
    if (node.type === "ClassDeclaration" || node.type === "ClassExpression") {
      return { object: node.id?.name ?? hint?.name ?? "<class>" };
    }
    if (node.type === "ClassBody" || node.type === "ObjectExpression") return hint;
    if ((node.type === "MethodDefinition" || node.type === "PropertyDefinition" || node.type === "Property")
        && child === node.value && !node.computed && isFunction(child) && (hint?.object || child.body.type === "BlockStatement")) {
      return { name: node.key.name ?? String(node.key.value), group: hint?.object ?? `object@${line(node)}` };
    }
    if (node.type === "AssignmentExpression" && child === node.right) {
      const name = dotted(node.left);
      if (child.type === "ObjectExpression") return { object: name.replace("module.exports", "exports") || "<object>" };
      if (/^(module\.)?exports\.\w+$/.test(name)) return { name: name.split(".").pop() };
      if (name && !name.includes(".")) return { name };
      if (/^\w+(\.prototype)?\.\w+$/.test(name)) return { name: name.split(".").pop(), group: name.split(".")[0] };
    }
    return null;
  }

  readModuleLinks() {
    for (const node of walk(this.tree)) {
      if (node.type === "ImportDeclaration") {
        for (const s of node.specifiers) {
          const name = s.type === "ImportSpecifier" ? s.imported.name ?? s.imported.value
            : s.type === "ImportDefaultSpecifier" ? "default" : "*";
          this.imports.set(s.local.name, { from: node.source.value, name });
        }
      } else if (node.type === "VariableDeclarator" && node.init?.type === "CallExpression"
          && dotted(node.init.callee) === "require" && node.init.arguments[0]?.type === "Literal") {
        const from = node.init.arguments[0].value;
        if (node.id.type === "Identifier") this.imports.set(node.id.name, { from, name: "*" });
        else for (const p of node.id.properties ?? []) {
          if (p.key && p.value?.type === "Identifier") this.imports.set(p.value.name, { from, name: p.key.name });
        }
      } else if (node.type === "ExportNamedDeclaration") {
        for (const s of node.specifiers) this.exports.set(s.exported.name, this.top.local.get(s.local.name));
      } else if (node.type === "ExportDefaultDeclaration") {
        const d = node.declaration;
        this.exports.set("default", this.top.local.get(d.id?.name ?? d.name));
      }
    }
  }

  exported(name) {
    return this.exports.get(name) ?? this.top.local.get(name) ?? null;
  }

  hasComment(from, to) {
    return this.comments.some((c) => c.line <= to && c.end >= from);
  }
}

/** Nodes that belong to a unit: its inline callbacks, but not its named inner functions. */
function ownNodes(unit) {
  unit.nodes ??= [...walk(unit.node, (n) => isFunction(n) && !unit.file.inline.has(n))]
    .filter((n) => !isFunction(n) || unit.file.inline.has(n) || n === unit.node);
  return unit.nodes;
}

const isDeclared = (unit, name) => {
  for (let u = unit; u; u = u.parent) if (u.declared.has(name)) return true;
  return Boolean(unit.file.project?.globals.has(name)) || unit.file.imports.has(name);
};

// ---------------------------------------------------------------- report

class Report {
  items = new Map();
  notes = [];
  collectionLoops = 0;
  unresolved = 0;

  add(rule, level, file, at, message) {
    this.items.set(`${file.name}\0${at}\0${rule}\0${level}\0${message}`, { file: file.name, at, rule, level, message });
  }

  violation(rule, unit, node, message) { this.add(rule, "VIOLATION", unit.file, line(node), message); }

  review(rule, unit, node, message) { this.add(rule, "REVIEW", unit.file, line(node), message); }
}

// ---------------------------------------------------------------- rule 1

/** The unit a call goes to, when that is certain from names alone. */
function resolve(files, unit, call) {
  const callee = unwrap(call.callee);
  const { file } = unit;
  if (callee?.type === "Identifier") {
    for (let u = unit; u; u = u.parent) {
      if (u.local.has(callee.name)) return u.local.get(callee.name);
      if (u.declared.has(callee.name) && !u.isTop) return null;
    }
    return linked(files, file, callee.name, null) ?? file.project?.functions.get(callee.name) ?? null;
  }
  const parts = dotted(callee).split(".");
  if (parts.length !== 2) return null;
  const [owner, method] = parts;
  if (owner === "this") return file.classes.get(ownerGroup(unit))?.get(method) ?? null;
  return file.classes.get(owner)?.get(method) ?? linked(files, file, owner, method);
}

function ownerGroup(unit) {
  for (let u = unit; u; u = u.parent) if (u.group) return u.group;
  return null;
}

function linked(files, file, name, member) {
  const link = file.imports.get(name);
  if (!link || !/^\.{1,2}\//.test(link.from)) return null;
  const base = path.resolve(path.dirname(file.name), link.from);
  const target = [base, `${base}.js`, `${base}.mjs`, `${base}.cjs`, path.join(base, "index.js")]
    .map((p) => files.get(p)).find(Boolean);
  if (!target) return null;
  return member ? (link.name === "*" ? target.exported(member) : null)
    : target.exported(link.name === "*" ? "default" : link.name);
}

/** Report every cycle in the call graph (strongly connected components, iterative). */
function checkRecursion(files, units, report) {
  const graph = new Map(units.map((u) => [u, new Set()]));
  for (const unit of units) {
    for (const node of ownNodes(unit)) {
      const target = node.type === "CallExpression" ? resolve(files, unit, node) : null;
      if (target && graph.has(target)) graph.get(unit).add(target);
    }
  }
  const index = new Map(), low = new Map(), onStack = new Set(), stack = [];
  for (const root of units) {
    const work = index.has(root) ? [] : [{ unit: root, next: [...graph.get(root)], at: 0 }];
    while (work.length > 0) {
      const frame = work[work.length - 1];
      const { unit } = frame;
      if (!index.has(unit)) {
        index.set(unit, index.size);
        low.set(unit, index.get(unit));
        stack.push(unit);
        onStack.add(unit);
      }
      if (frame.at < frame.next.length) {
        const target = frame.next[frame.at];
        frame.at += 1;
        if (!index.has(target)) work.push({ unit: target, next: [...graph.get(target)], at: 0 });
        else if (onStack.has(target)) low.set(unit, Math.min(low.get(unit), index.get(target)));
        continue;
      }
      work.pop();
      const parent = work[work.length - 1]?.unit;
      if (parent) low.set(parent, Math.min(low.get(parent), low.get(unit)));
      if (low.get(unit) !== index.get(unit)) continue;
      const group = stack.splice(stack.indexOf(unit));
      group.forEach((u) => onStack.delete(u));
      if (group.length > 1 || graph.get(unit).has(unit)) {
        const kind = group.length > 1 ? "indirect recursion between" : "direct recursion in";
        report.violation(1, group[0], group[0].node, `${kind} ${group.map((u) => u.name).join(", ")}`);
      }
    }
  }
}

function checkJumps(unit, report) {
  for (const node of ownNodes(unit)) {
    if (node.type === "LabeledStatement") {
      report.violation(1, unit, node, `label '${node.label.name}': works as a goto`);
    } else if (node.type === "TryStatement" && node.handler) {
      for (const n of walk(node.block, isFunction)) {
        if (n.type === "ThrowStatement") report.review(1, unit, n, "throw caught in the same function: works as a goto");
      }
    } else if (node.type === "CallExpression" && dotted(node.callee) === "process.exit"
        && !unit.isTop && unit.name !== "main") {
      report.review(1, unit, node, "process.exit() outside main: return an error instead");
    } else if (node.type === "CallExpression" && restartsItself(unit, node)) {
      report.review(2, unit, node, `${unit.name} schedules itself again: confirm a limit on the number of runs`);
    }
  }
}

function restartsItself(unit, call) {
  const name = dotted(call.callee);
  const first = call.arguments[0];
  if (/^(?:setTimeout|setImmediate|queueMicrotask|requestAnimationFrame)$/.test(name)) {
    return first && !unit.isTop && (first.name === unit.name
      || (isFunction(first) && [...walk(first)].some((n) => n.type === "CallExpression" && dotted(n.callee) === unit.name)));
  }
  return name === "ScriptApp.newTrigger" && first?.value === unit.name;
}

// ---------------------------------------------------------------- rule 2

function leavesLoop(loop) {
  const todo = [[loop.body, false]];
  while (todo.length > 0) {
    const [node, nested] = todo.pop();
    if (node.type === "ReturnStatement" || node.type === "ThrowStatement") return true;
    if (node.type === "BreakStatement" && (!nested || node.label)) return true;
    if (isFunction(node)) continue;
    const deeper = nested || LOOPS.has(node.type) || node.type === "SwitchStatement";
    for (const child of children(node)) todo.push([child, deeper]);
  }
  return false;
}

/** True if `name` is assigned in the node; topOnly: only by a top-level statement of a block. */
function changes(file, name, node, topOnly = false) {
  const nodes = topOnly
    ? (node.type === "BlockStatement" ? node.body : [node]).map((s) => s.expression).filter(Boolean)
    : [node, ...walk(node, isFunction)];
  return nodes.some((n) => (n.type === "UpdateExpression" && text(file, n.argument) === name)
    || (n.type === "AssignmentExpression" && text(file, n.left) === name));
}

function whyUnbounded(unit, loop) {
  const { file } = unit;
  const parts = [];
  const todo = [loop.test];
  while (todo.length > 0) {
    const n = todo.pop();
    if (n.type === "LogicalExpression" && n.operator === "&&") todo.push(n.right, n.left);
    else parts.push(n);
  }
  let reason = "no comparison with a constant upper bound in the condition";
  const skips = [...walk(loop.body, isFunction)].some((n) => n.type === "ContinueStatement");
  for (const part of parts) {
    if (part.type !== "BinaryExpression" || !/^[<>]=?$/.test(part.operator)) continue;
    let { left, right, operator } = part;
    if (isConstant(left)) [left, right, operator] = [right, left, operator.includes(">") ? "<" : ">"];
    const isLength = right.type === "MemberExpression" && /^(length|size)$/.test(propertyName(right));
    if (!isConstant(right) && !isLength) continue;
    const name = text(file, left);
    const steps = loop.update && changes(file, name, loop.update);
    if (steps && changes(file, name, loop.body)) {
      reason = `'${name}' is also changed inside the loop body`;
    } else if (!steps && !(changes(file, name, left) || (!skips && changes(file, name, loop.body, true)))) {
      reason = `cannot see '${name}' advance on every iteration`;
    } else if (operator.startsWith(">")) {
      const start = loop.init?.declarations?.[0]?.init;
      const size = start && [start, ...walk(start)].some((n) => n.type === "MemberExpression" && propertyName(n) === "length");
      if (isConstant(start)) return null;
      if (size) return "collection";
      reason = `counts down from a value of '${name}' that is not a visible constant`;
    } else if (isLength) {
      const box = text(file, right.object);
      const grow = [...walk(loop.body, isFunction)].find((n) => n.type === "CallExpression"
        && n.callee.type === "MemberExpression" && GROWERS.has(propertyName(n.callee)) && text(file, n.callee.object) === box);
      if (!grow) return "collection";
      reason = `'${box}' can grow inside the loop`;
    } else {
      return null;
    }
  }
  return reason;
}

function sourceKind(input) {
  const node = unwrap(input);
  if (node.type === "ArrayExpression" || node.type === "Literal") return "fixed";
  if (node.type === "Identifier" || node.type === "MemberExpression" || node.type === "LogicalExpression") return "collection";
  if (node.type === "CallExpression" && node.callee.type === "MemberExpression"
      && IN_MEMORY.has(propertyName(node.callee))) return "collection";
  if (node.type === "NewExpression" && /^(Set|Map|Array)$/.test(dotted(node.callee))) return "collection";
  return "unknown";
}

function checkLoops(unit, report) {
  for (const loop of ownNodes(unit)) {
    if (!LOOPS.has(loop.type)) continue;
    if (loop.type === "ForInStatement" || loop.type === "ForOfStatement") {
      const kind = loop.await ? "unknown" : sourceKind(loop.right);
      if (kind === "unknown") {
        report.review(2, unit, loop, `loops over ${text(unit.file, loop.right)}: confirm it is finite and limited`);
      } else if (kind === "collection") {
        report.collectionLoops += 1;
      }
      const box = text(unit.file, loop.right);
      for (const n of walk(loop.body, isFunction)) {
        if (n.type === "CallExpression" && n.callee.type === "MemberExpression"
            && RESIZERS.has(propertyName(n.callee)) && text(unit.file, n.callee.object) === box) {
          report.violation(2, unit, n, `changes '${box}' while looping over it`);
        }
      }
    } else if (isTrue(loop.test)) {
      if (leavesLoop(loop)) report.violation(2, unit, loop, "endless loop with an exit: no upper bound");
      else report.review(2, unit, loop, "endless loop: allowed only if meant never to end (service)");
    } else {
      const reason = whyUnbounded(unit, loop);
      if (reason === "collection") report.collectionLoops += 1;
      else if (reason) report.review(2, unit, loop, `bound not shown: ${reason}`);
    }
  }
}

/** The object literal passed as options, also when it is held in a const of the same function. */
function optionsOf(unit, argument) {
  if (!argument) return { type: "ObjectExpression", properties: [] };
  if (argument.type === "ObjectExpression") return argument;
  if (argument.type !== "Identifier") return null;
  const found = [...ownNodes(unit), ...ownNodes(unit.file.top)].find((n) => n.type === "VariableDeclarator"
    && n.id.name === argument.name && n.init?.type === "ObjectExpression");
  return found?.init ?? null;
}

const option = (options, name) => options?.properties.find((p) => (p.key?.name ?? p.key?.value) === name)?.value;
const hasSpread = (options) => options?.properties.some((p) => p.type === "SpreadElement");

function checkWaits(unit, report) {
  for (const node of ownNodes(unit)) {
    if (node.type !== "CallExpression") continue;
    const name = dotted(node.callee);
    if (name === "setInterval" && !/clearInterval\s*\(/.test(unit.file.source)) {
      report.review(2, unit, node, "setInterval() is never cleared in this file");
    }
    if (isDeclared(unit, "fetch") && name === "fetch") continue;
    if (name === "UrlFetchApp.fetch" || name === "fetch") {
      const key = name === "fetch" ? "signal" : "timeoutSeconds";
      const options = optionsOf(unit, node.arguments[1]);
      if (options && (option(options, key) || hasSpread(options))) continue;
      const why = !options ? `cannot see the options: confirm ${key} is set`
        : name === "fetch" ? "without signal (AbortSignal.timeout) has no time limit of its own"
          : "without timeoutSeconds can use up the whole run time";
      report.review(2, unit, node, `${name}() ${why}`);
    }
  }
}

// ---------------------------------------------------------------- rules 3 to 6

function topVariables(file) {
  const found = new Map();
  for (const statement of file.tree.body) {
    const d = statement.type === "ExportNamedDeclaration" ? statement.declaration : statement;
    if (d?.type !== "VariableDeclaration") continue;
    for (const v of d.declarations) {
      if (v.id.type !== "Identifier" || (v.init && isFunction(v.init))) continue;
      const box = v.init && (v.init.type === "ArrayExpression" || v.init.type === "ObjectExpression"
        || (v.init.type === "NewExpression" && /^(Map|Set|Array)$/.test(dotted(v.init.callee))));
      found.set(v.id.name, { node: v, kind: d.kind, box, exported: d !== statement });
    }
  }
  return found;
}

function hidesTop(unit, name) {
  for (let u = unit; u && !u.isTop; u = u.parent) if (u.declared.has(name)) return true;
  return false;
}

function checkTopState(file, peers, report) {
  const variables = topVariables(file);
  const used = new Map([...variables.keys()].map((n) => [n, new Set()]));
  for (const unit of peers.flatMap((f) => f.units)) {
    for (const node of ownNodes(unit)) {
      if (node.type === "Identifier" && used.has(node.name) && !hidesTop(unit, node.name)) used.get(node.name).add(unit);
      let box = null, change = "";
      if (node.type === "CallExpression" && node.callee.type === "MemberExpression" && GROWERS.has(propertyName(node.callee))) {
        box = node.callee.object;
      } else if (node.type === "AssignmentExpression" && node.left.type === "MemberExpression" && node.left.computed) {
        box = node.left.object;
      } else if (node.type === "AssignmentExpression" || node.type === "UpdateExpression") {
        change = (node.left ?? node.argument).name ?? "";
      }
      if (box?.type === "Identifier" && variables.get(box.name)?.box && !hidesTop(unit, box.name)) {
        report.review(3, unit, node, `top-level '${box.name}' can grow in ${unit.name}: confirm a limit`);
      }
      if (variables.has(change) && !hidesTop(unit, change)) {
        report.violation(6, unit, node, `${unit.name} changes top-level '${change}': pass and return it instead`);
      }
    }
  }
  const outside = new Set(ownNodes(file.top).filter((n) => n.type === "Identifier").map((n) => n.name));
  for (const [name, v] of variables) {
    const reads = ownNodes(file.top).filter((n) => n.type === "Identifier" && n.name === name).length;
    if (v.exported || CONSTANT.test(name) || file.classes.has(name) || (outside.has(name) && reads > 1) || used.get(name).size !== 1) continue;
    report.review(6, file.top, v.node, `'${name}' is top-level but only ${[...used.get(name)][0].name} uses it`);
  }
}

function checkScope(unit, report) {
  for (const node of ownNodes(unit)) {
    if (node.type === "AssignmentExpression") {
      const root = dotted(node.left).split(".");
      if (node.left.type === "Identifier" && node.left.name !== "exports" && !isDeclared(unit, node.left.name)) {
        report.violation(6, unit, node, `'${node.left.name}' is never declared: creates a global variable`);
      } else if (root.length > 1 && /^(globalThis|window|global)$/.test(root[0]) && !isDeclared(unit, root[0])) {
        report.violation(6, unit, node, `sets ${root.join(".")}, a global variable`);
      }
    }
  }
}

function checkVar(file, report) {
  const lines = [...walk(file.tree)].filter((n) => n.type === "VariableDeclaration" && n.kind === "var")
    .map(line).sort((a, b) => a - b);
  if (lines.length > 0) {
    report.add(6, "VIOLATION", file, lines[0],
      `var used ${lines.length} time(s) from here on: it has function or global scope, use const or let`);
  }
}

function checkMemory(unit, report) {
  for (const node of ownNodes(unit)) {
    if (node.type !== "CallExpression") continue;
    const name = lastName(node.callee) || (node.callee.type === "MemberExpression" ? propertyName(node.callee) : "");
    if (/^readFile(Sync)?$/.test(name)) {
      report.review(3, unit, node, `${name}() loads the whole file: confirm a size limit`);
    } else if (name === "getDataRange") {
      report.review(3, unit, node, "getDataRange() loads the whole sheet: confirm a row limit");
    }
  }
}

function codeLines(file) {
  file.codeLines ??= new Set([...acorn.tokenizer(file.source, {
    ecmaVersion: "latest", sourceType: file.tree.sourceType, locations: true, allowHashBang: true,
  })].flatMap((t) => Array.from({ length: t.loc.end.line - t.loc.start.line + 1 }, (_, k) => t.loc.start.line + k)));
  return file.codeLines;
}

function checkLength(unit, report) {
  const { file } = unit;
  let lines;
  try {
    lines = codeLines(file);
  } catch {
    lines = null;     // the plain tokenizer cannot read a few valid files; count every line instead
  }
  let size = 0;
  // Top-level code next to functions is mostly tables and exports, so only its statements count.
  if (!unit.isTop || file.units.length === 0) {
    for (let n = unit.line; n <= unit.node.loc.end.line; n += 1) size += !lines || lines.has(n) ? 1 : 0;
  }
  const statements = ownNodes(unit).filter((n) => /(Statement|Declaration)$/.test(n.type)
    && !/^(Block|Import|Export|Function|Class)/.test(n.type)
    && !(unit.isTop && n.type === "VariableDeclaration" && unit.node.body.includes(n))).length;
  size = Math.max(size, statements);
  if (size > MAX_LINES) {
    report.violation(4, unit, unit.node, `${unit.isTop ? "top-level code" : unit.name} is ${size} lines (limit ${MAX_LINES})`);
  }
}

/** Return the number of checks that count: guards that throw, and assert-style calls. */
function checkAssertions(unit, report) {
  let count = 0;
  for (const node of ownNodes(unit)) {
    if (node.type === "IfStatement") {
      const body = node.consequent.type === "BlockStatement" ? node.consequent.body.at(-1) : node.consequent;
      if (body?.type !== "ThrowStatement") continue;
      if (node.test.type === "Literal") report.violation(5, unit, node, "check can never change outcome");
      else count += 1;
      continue;
    }
    if (node.type !== "CallExpression") continue;
    const name = dotted(node.callee);
    if (name === "console.assert") {
      report.review(5, unit, node, "console.assert() only logs: use a guard that throws");
      continue;
    }
    if (NOT_A_CHECK.test(name) || (!CHECK_CALL.test(name) && !name.startsWith("assert."))) continue;
    const single = !name.startsWith("assert.") || name === "assert.ok";
    if (node.arguments.length > 0 && (single ? node.arguments.slice(0, 1) : node.arguments).every((a) => a.type === "Literal")) {
      report.violation(5, unit, node, "assertion can never change outcome");
      continue;
    }
    count += 1;
    const inside = node.arguments.flatMap((a) => [a, ...walk(a)]);
    if (inside.some((n) => /^(AssignmentExpression|UpdateExpression|AwaitExpression)$/.test(n.type))) {
      report.violation(5, unit, node, "side effect inside an assertion");
    } else if (inside.some((n) => n.type === "CallExpression" && !PURE.has(n.callee.name ?? propertyName(n.callee)))) {
      report.review(5, unit, node, "function call inside an assertion: confirm no side effect");
    }
  }
  return count;
}

// ---------------------------------------------------------------- rule 7

const returnsValue = (unit) => (unit.node.type === "ArrowFunctionExpression" && unit.node.expression)
  || [...walk(unit.node.body, isFunction)].some((n) => n.type === "ReturnStatement" && n.argument
    && n.argument.type !== "ThisExpression"           // fluent method: nothing to check
    && !(n.argument.type === "Identifier" && n.argument.name === "undefined"));

const isEmptyFunction = (node) => isFunction(node) && node.body.type === "BlockStatement" && node.body.body.length === 0;

function checkErrors(unit, report) {
  for (const node of ownNodes(unit)) {
    if (node.type === "CatchClause") {
      const inner = [...walk(node.body, isFunction)];
      if (node.body.body.length === 0) {
        const commented = unit.file.hasComment(line(node), node.loc.end.line);
        const add = commented ? "review" : "violation";
        report[add](7, unit, node, "error is caught and ignored");
      } else if (!inner.some((n) => n.type === "ThrowStatement" || n.type === "ReturnStatement")
          && node.body.body.every((s) => /^(console|Logger)\./.test(dotted(s.expression?.callee ?? s)))) {
        report.review(7, unit, node, "error is only logged: confirm the caller learns of it");
      }
    } else if (node.type === "CallExpression" && node.callee.type === "MemberExpression") {
      const name = propertyName(node.callee);
      if (name === "catch" && node.arguments[0] && isEmptyFunction(node.arguments[0])) {
        report.violation(7, unit, node, ".catch() ignores the error");
      } else if (name === "forEach" && node.arguments[0]?.async) {
        report.violation(7, unit, node, "forEach(async ...) drops the promises: use for...of with await, or Promise.all");
      }
    }
  }
}

function chainNames(node) {
  const names = [];
  let n = unwrap(node);
  while (n?.type === "CallExpression" && n.callee.type === "MemberExpression") {
    names.push(propertyName(n.callee));
    n = unwrap(n.callee.object);
  }
  return { names, root: n };
}

function checkReturns(files, unit, report) {
  for (const node of ownNodes(unit)) {
    if (node.type !== "ExpressionStatement") continue;
    let value = node.expression;
    if (value.type === "UnaryExpression" && value.operator === "void") {
      if (value.argument.type === "CallExpression" && !unit.file.hasComment(line(node) - 1, line(node))) {
        report.review(7, unit, node, "void call: add a comment saying why the result does not matter");
      }
      continue;
    }
    const awaited = value.type === "AwaitExpression";
    value = unwrap(value);
    if (value?.type !== "CallExpression") continue;
    const name = dotted(value.callee), target = resolve(files, unit, value);
    const { names, root } = chainNames(value);
    if (target?.node.async && !awaited) {
      report.violation(7, unit, node, `${target.name}() is async and not awaited: its errors are lost`);
    } else if (target && returnsValue(target) && !CHECK_CALL.test(target.name)) {
      report.violation(7, unit, node, `return value of ${target.name}() ignored`);
    } else if (!awaited && (HTTP.test(name) || /^Promise\.(all|any|race)$/.test(name))
        && !(name === "fetch" && isDeclared(unit, "fetch"))) {
      report.violation(7, unit, node, `${name}() is not awaited: its errors are lost`);
    } else if (!awaited && names.includes("then") && !names.includes("catch")) {
      const what = root ? text(unit.file, root, 30) : "promise";
      report.violation(7, unit, node, `${what}.then() without .catch() or await: its errors are lost`);
    }
  }
}

function checkHttpStatus(unit, report) {
  const nodes = ownNodes(unit);
  const seen = new Set(nodes.filter((n) => n.type === "MemberExpression").map(propertyName));
  for (const node of nodes) {
    if (node.type === "ObjectPattern") node.properties.forEach((p) => seen.add(p.key?.name));
  }
  for (const node of nodes) {
    if (node.type !== "CallExpression") continue;
    const name = dotted(node.callee);
    if (name === "fetch" && !isDeclared(unit, "fetch") && !seen.has("ok") && !seen.has("status")) {
      report.review(7, unit, node, `fetch() does not fail on HTTP 4xx or 5xx: .ok not checked in ${unit.name}`);
    } else if (/^UrlFetchApp\.fetch(All)?$/.test(name) && !seen.has("getResponseCode")) {
      const muted = option(optionsOf(unit, node.arguments[1]), "muteHttpExceptions")?.value === true;
      if (muted || name.endsWith("All")) {
        const add = muted ? "violation" : "review";
        report[add](7, unit, node, `${name}(): getResponseCode() not checked in ${unit.name}`);
      }
    }
  }
}

function checkParams(unit, report) {
  const tested = new Set();
  const add = (node) => namesIn(node).forEach((n) => tested.add(n));
  for (const n of ownNodes(unit)) {
    if (/^(If|While|DoWhile)Statement$|^ConditionalExpression$/.test(n.type)) add(n.test);
    else if (n.type === "SwitchStatement") add(n.discriminant);
    else if (n.type === "LogicalExpression" || (n.type === "BinaryExpression" && /[<>=]/.test(n.operator))) add(n);
    else if (n.type === "CallExpression" && (CHECK_CALL.test(dotted(n.callee)) || dotted(n.callee).startsWith("assert."))) add(n);
  }
  const missing = unit.params.filter((p) => !tested.has(p) && !p.startsWith("_"));
  if (missing.length > 0 && !CHECK_CALL.test(unit.name)) report.review(7, unit, unit.node, `${unit.name}: parameter never tested: ${missing.join(", ")}`);
}

// ---------------------------------------------------------------- rules 8 to 10

/** Return the number of environment branches. */
function checkDynamic(unit, report) {
  let branches = 0;
  for (const node of ownNodes(unit)) {
    if (node.type === "WithStatement") report.violation(8, unit, node, "with statement");
    if (node.type === "CallExpression" || node.type === "NewExpression") {
      const name = dotted(node.callee), first = node.arguments[0];
      if (name === "eval" || name === "Function") report.violation(8, unit, node, `${name}() runs text as code`);
      else if (/^set(Timeout|Interval)$/.test(name) && first?.type === "Literal") {
        report.violation(8, unit, node, `${name}() runs text as code`);
      } else if (name === "Proxy") report.review(8, unit, node, "Proxy changes what plain property access does");
      else if (name === "require" && first && first.type !== "Literal") {
        report.review(8, unit, node, "loads a module chosen at run time");
      }
    } else if (node.type === "ImportExpression" && node.source.type !== "Literal") {
      report.review(8, unit, node, "loads a module chosen at run time");
    } else if (node.type === "AssignmentExpression") {
      const [root, second] = dotted(node.left).split(".");
      if (second === "prototype" && NATIVE.has(root)) report.violation(8, unit, node, `changes built-in ${root}.prototype`);
    } else if (/^(IfStatement|ConditionalExpression)$/.test(node.type)) {
      const parts = [node.test, ...walk(node.test)];
      const environment = parts.some((n) => /^process\.(platform|version|versions|env\.NODE_ENV)/.test(dotted(n))
        || (n.type === "UnaryExpression" && n.operator === "typeof"
          && /^(window|document|module|require|process|global|globalThis|self|define)$/.test(n.argument.name)));
      if (environment) {
        branches += 1;
        report.review(8, unit, node, "environment branch: justify it in a comment");
      }
    }
  }
  return branches;
}

function checkIndirection(unit, report) {
  const parents = new Map();
  for (const n of [unit.node, ...ownNodes(unit)]) for (const c of children(n)) parents.set(c, n);
  for (const node of ownNodes(unit)) {
    if (node.type === "CallExpression") {
      const callee = unwrap(node.callee);
      if (callee?.type === "MemberExpression" && callee.computed && callee.property.type !== "Literal") {
        report.unresolved += 1;
        report.violation(9, unit, node, `calls ${text(unit.file, callee, 50)}: target chosen at run time`);
      } else if (callee?.type === "Identifier" && unit.params.includes(callee.name)) {
        report.unresolved += 1;
        report.review(9, unit, node, `calls '${callee.name}', a function passed in`);
      }
    }
    if (node.type !== "MemberExpression") continue;
    let parent = parents.get(node);
    if (parent?.type === "ChainExpression") parent = parents.get(parent);
    if (parent?.type === "MemberExpression" && unwrap(parent.object) === node) continue;    // only the outermost link
    let depth = 0;
    let inner = parent?.type === "CallExpression" && unwrap(parent.callee) === node ? unwrap(node.object) : node;
    while (inner?.type === "MemberExpression") {
      depth += propertyName(inner) === "length" ? 0 : 1;
      inner = unwrap(inner.object);
    }
    if (inner?.type === "Identifier" && (!isDeclared(unit, inner.name) || unit.file.imports.has(inner.name))) continue;
    depth -= inner?.type === "ThisExpression" ? 1 : 0;
    if (depth > MAX_CHAIN) {
      report.review(9, unit, node, `${text(unit.file, node)}: ${depth} levels deep, check each one`);
    }
  }
}

/** Triggers and menus name their handler as text; a wrong name fails only when it fires. */
function checkHandlerNames(unit, report) {
  const { project } = unit.file;
  if (!project?.complete) return;
  for (const node of ownNodes(unit)) {
    if (node.type !== "CallExpression") continue;
    const name = dotted(node.callee) || (node.callee.type === "MemberExpression" ? propertyName(node.callee) : "");
    const at = name === "ScriptApp.newTrigger" || name === "setFunctionName" ? 0
      : name.endsWith("addItem") && node.arguments.length === 2 && /Menu\(/.test(text(unit.file, node, 2000)) ? 1 : -1;
    const handler = at >= 0 ? node.arguments[at] : null;
    if (typeof handler?.value === "string" && !handler.value.includes(".") && !project.functions.has(handler.value)) {
      report.violation(9, unit, handler, `handler '${handler.value}' does not exist in this project`);
    }
  }
}

function checkSilencers(file, report) {
  for (const c of file.comments) {
    const m = SILENCER.exec(c.text);
    if (m) report.add(10, "VIOLATION", file, c.line, `'${m[1]}' silences a warning: fix the cause instead`);
  }
}

// ---------------------------------------------------------------- main

function collectPaths(args) {
  const paths = new Set(), skipped = new Set(), scanned = new Set();
  let typescript = 0;
  const visit = (dir) => {
    scanned.add(path.resolve(dir));
    for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => (a.name < b.name ? -1 : 1))) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (SKIP_DIRS.has(entry.name)) skipped.add(entry.name);
        else visit(full);
      } else if (/\.min\.js$/.test(entry.name)) skipped.add(entry.name);
      else if (EXTENSIONS.has(path.extname(entry.name))) paths.add(full);
      else if (/\.(ts|tsx|jsx)$/.test(entry.name)) typescript += 1;
    }
  };
  for (const arg of args) {
    if (!fs.existsSync(arg)) return { error: `no such file or directory: ${arg}` };
    if (fs.statSync(arg).isDirectory()) visit(arg);
    else if (EXTENSIONS.has(path.extname(arg))) paths.add(arg);
    else return { error: `not a .js, .mjs, .cjs or .gs file: ${arg}` };
  }
  return { paths: [...paths], skipped, scanned, typescript };
}

/** The folder of the Apps Script project a file belongs to, or null. */
function projectRoot(filename) {
  const start = path.dirname(path.resolve(filename));
  for (let dir = start; ; dir = path.dirname(dir)) {
    if (fs.existsSync(path.join(dir, "appsscript.json"))) return dir;
    if (dir === path.dirname(dir)) return path.extname(filename) === ".gs" ? start : null;
  }
}

function load(paths, scanned, report) {
  const files = new Map(), projects = new Map();
  let failed = 0;
  for (const name of paths) {
    const root = projectRoot(name);
    if (root && !projects.has(root)) {
      projects.set(root, { root, files: [], functions: new Map(), globals: new Set(), complete: scanned.has(root) });
    }
    const project = root ? projects.get(root) : null;
    try {
      const file = new SourceFile(name, project);
      files.set(path.resolve(name), file);
      project?.files.push(file);
    } catch (error) {
      report.notes.push(`${name}: not parsed (${error.message}); not checked`);
      if (project) project.complete = false;
      failed += 1;
    }
  }
  for (const project of projects.values()) {
    for (const file of project.files) {
      file.top.local.forEach((unit, name) => project.functions.set(name, unit));
      file.top.declared.forEach((name) => project.globals.add(name));
    }
    if (fs.readdirSync(project.root).some((n) => n.endsWith(".html"))) {
      report.notes.push(`${project.root}: scripts inside .html files are not checked`);
    }
  }
  return { files, projects, failed };
}

function main(args) {
  if (args.length === 0 || args[0] === "-h" || args[0] === "--help") {
    const source = fs.readFileSync(fileURLToPath(import.meta.url), "utf8");
    console.log(source.slice(source.indexOf("/*") + 3, source.indexOf("*/")).trim());
    return args.length === 0 ? 2 : 0;
  }
  const { paths, skipped, scanned, typescript, error } = collectPaths(args);
  if (error || paths.length === 0) {
    console.error(`p10js: ${error ?? "no .js, .mjs, .cjs or .gs files found"}`);
    return 2;
  }
  const report = new Report();
  const { files, projects, failed } = load(paths, scanned, report);
  if (typescript > 0) report.notes.push(`${typescript} .ts, .tsx or .jsx file(s) not checked: not supported`);
  if (skipped.size > 0) report.notes.push(`skipped: ${[...skipped].join(", ")}`);
  const all = [...files.values()];
  let asserts = 0, branches = 0;
  for (const unit of all.flatMap((f) => [f.top, ...f.units])) {
    checkJumps(unit, report);
    checkLoops(unit, report);
    checkWaits(unit, report);
    checkMemory(unit, report);
    checkLength(unit, report);
    asserts += checkAssertions(unit, report);
    checkScope(unit, report);
    checkErrors(unit, report);
    checkReturns(files, unit, report);
    checkHttpStatus(unit, report);
    checkParams(unit, report);
    branches += checkDynamic(unit, report);
    checkIndirection(unit, report);
    checkHandlerNames(unit, report);
  }
  checkRecursion(files, all.flatMap((f) => f.units), report);
  for (const file of all) {
    checkTopState(file, file.project ? file.project.files : [file], report);
    checkSilencers(file, report);
    checkVar(file, report);
  }
  // A file without named functions is one function: its top-level code.
  const units = all.reduce((n, f) => n + (f.units.length || (f.tree.body.length > 0 ? 1 : 0)), 0);
  return summary(report, { files: all.length, units, asserts, branches, failed, projects: projects.size });
}

function summary(report, { files, units, asserts, branches, failed, projects }) {
  const density = units ? asserts / units : 0;
  const items = [...report.items.values()].sort((a, b) => (a.file < b.file ? -1 : a.file > b.file ? 1
    : a.at - b.at || a.rule - b.rule || (a.message < b.message ? -1 : 1)));
  const totals = new Map();
  const bump = (rule, level) => totals.set(`${rule} ${level}`, (totals.get(`${rule} ${level}`) ?? 0) + 1);
  items.forEach((i) => bump(i.rule, i.level));
  if (units && density < MIN_ASSERTS) bump(5, "VIOLATION");
  if (branches > MAX_CONDITIONALS) bump(8, "VIOLATION");

  const out = items.map((i) => `${i.file}:${i.at}: R${i.rule} ${i.level}  ${i.message}`);
  out.push("", `Files ${files}, functions ${units}, assertions and guards ${asserts}`
    + (projects ? `, Apps Script projects ${projects}` : ""));
  const verdict = (ok) => (ok ? "ok" : "VIOLATION");
  if (units) out.push(`R5 assertion density ${density.toFixed(2)} per function (minimum ${MIN_ASSERTS.toFixed(1)}): ${verdict(density >= MIN_ASSERTS)}`);
  out.push(`R8 environment branches ${branches} (maximum ${MAX_CONDITIONALS}): ${verdict(branches <= MAX_CONDITIONALS)}`);
  let violations = 0;
  for (let rule = 1; rule <= 10; rule += 1) {
    const v = totals.get(`${rule} VIOLATION`) ?? 0, r = totals.get(`${rule} REVIEW`) ?? 0;
    violations += v;
    if (v || r) out.push(`R${rule}: ${v} violation(s), ${r} to review`);
  }
  if (report.collectionLoops) {
    out.push(`R2: ${report.collectionLoops} loop(s) over a named collection accepted without proof; `
      + "they are bounded only if the collection is (Rule 3)");
  }
  out.push("Not checked here: R10 ESLint warnings, types, values that arrive at run time.");
  if (report.unresolved) out.push(`NOTE ${report.unresolved} call(s) through a value: absence of recursion is not shown (Rule 1)`);
  report.notes.forEach((n) => out.push(`NOTE ${n}`));
  console.log(out.join("\n"));
  if (failed) return 2;
  return violations > 0 ? 1 : 0;
}

process.exitCode = main(process.argv.slice(2));
