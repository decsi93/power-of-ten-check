#!/usr/bin/env node
/*
Check Swift and Dart source against the adaptation of Holzmann's Power of Ten.

Usage:  node p10sd.mjs PATH [PATH ...]      (files, or directories to search)

The rules were written for C. references/swift.md and references/dart.md say what
each one means here.

Each finding is one line:  file:line: R<rule> VIOLATION|REVIEW  message
  VIOLATION  the code breaks the adapted rule
  REVIEW     the tool cannot decide; a person or Claude must read the code

Exit code: 0 no violations, 1 violations found, 2 bad usage or code not fully read.

This reads the syntax tree and never runs the code. It does not resolve types, so an
empty report is not proof of compliance. Rule 10 (zero warnings) needs the compiler and
linter; only marks in the code that silence warnings are reported here.

Node 18+. The parser (tree-sitter) and both grammars are in vendor/tree-sitter.
*/

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Language, Parser } from "./vendor/tree-sitter/web-tree-sitter.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MAX_LINES = 60;        // Rule 4
const MIN_ASSERTS = 2.0;     // Rule 5, average per function
const MAX_CONDITIONALS = 2;  // Rule 8, #if and platform branches
const MAX_CHAIN = 2;         // Rule 9, levels of index access into untyped data

const SKIP_DIRS = new Set([".git", ".build", "build", "Pods", "Carthage", "DerivedData", ".dart_tool", "node_modules"]);
const GENERATED = /\.(g|freezed|mocks|gr|config|pb|pbenum|pbjson|pbserver)\.dart$|\.(pb|generated)\.swift$|_generated\.dart$/;
const TEST_FILE = /(^|\/)(tests?|integration_test)\/|_test\.dart$|Tests?\.swift$/i;
const CHECK_CALL = /^_?(?:assert\w*|check|ensure|require|invariant|verify|precondition|expect|XCT\w+)_?$/;
const GROWERS = new Set(["append", "insert", "add", "addAll", "putIfAbsent", "updateValue", "addEntries", "merge"]);
const RESIZERS = new Set([...GROWERS, "remove", "removeAll", "removeAt", "removeLast", "removeFirst", "removeWhere", "popLast", "clear"]);
const IN_MEMORY = new Set(["enumerated", "reversed", "sorted", "map", "filter", "compactMap", "flatMap", "keys", "values",
  "prefix", "suffix", "dropFirst", "dropLast", "zip", "indices", "split", "components", "where", "toList", "toSet",
  "entries", "take", "skip", "expand", "asMap", "shuffled", "union", "intersection", "subtracting", "whereType", "indexed"]);
// Closures given to these run at once; any other closure may run later.
const RUNS_NOW = new Set(["map", "filter", "compactMap", "flatMap", "forEach", "reduce", "contains", "first", "allSatisfy",
  "where", "any", "every", "fold", "expand", "sorted", "sort", "firstWhere", "lastWhere", "indexWhere", "sync", "generate",
  "withLock", "removeAll", "removeWhere", "min", "max", "takeWhile", "skipWhile", "setState"]);

// ---------------------------------------------------------------- tree

/** Plain copy of a parser node. Comments are moved out so that they never sit between two parts of a statement. */
class Node {
  constructor(raw, file, parent, field) {
    this.file = file;
    this.parent = parent;
    this.field = field;
    this.type = raw.type;
    this.missing = raw.isMissing;
    this.row = raw.startPosition.row + 1;
    this.endRow = raw.endPosition.row + 1;
    this.start = raw.startIndex;
    this.end = raw.endIndex;
    this.kids = [];
  }

  get text() { return this.file.source.slice(this.start, this.end); }

  get compact() { return this.text.replace(/\s+/g, ""); }

  kid(...types) { return this.kids.find((k) => types.includes(k.type)) ?? null; }

  part(field) { return this.kids.find((k) => k.field === field) ?? null; }
}

function copyTree(raw, file) {
  const root = new Node(raw, file, null, null);
  const todo = [[raw, root]];
  while (todo.length > 0) {
    const [from, to] = todo.pop();
    from.children.forEach((child, i) => {
      if (/comment/.test(child.type)) {
        file.comments.push({ text: child.text, row: child.startPosition.row + 1, endRow: child.endPosition.row + 1 });
        return;
      }
      const copy = new Node(child, file, to, from.fieldNameForChild(i));
      to.kids.push(copy);
      todo.push([child, copy]);
    });
  }
  return root;
}

/** Every node below `root` in source order, without going into nodes for which stop(node) is true. */
function* walk(root, stop = () => false) {
  const todo = [...root.kids].reverse();
  while (todo.length > 0) {
    const node = todo.pop();
    yield node;
    if (!stop(node)) for (let i = node.kids.length - 1; i >= 0; i -= 1) todo.push(node.kids[i]);
  }
}

const isString = (node) => /string_literal$/.test(node.type);

/** The words and signs of some nodes, with each string literal as one item. */
function tokens(...nodes) {
  const out = [];
  for (const node of nodes.filter(Boolean)) {
    if (isString(node)) { out.push('""'); continue; }
    if (node.kids.length === 0) { out.push(node.text); continue; }
    for (const n of walk(node, isString)) {
      if (isString(n)) out.push('""');
      else if (n.kids.length === 0 && !n.missing) out.push(n.text);
    }
  }
  return out;
}

function splitTop(list, separators) {
  const parts = [[]];
  let depth = 0;
  for (const t of list) {
    if (/^[([{]$/.test(t)) depth += 1;
    else if (/^[)\]}]$/.test(t)) depth -= 1;
    if (depth === 0 && separators.includes(t)) parts.push([]);
    else parts.at(-1).push(t);
  }
  return parts;
}

// ---------------------------------------------------------------- the two languages

const typeText = (nodes) => nodes.map((n) => n.compact).join("");
const isLogging = (name) => /^(print|debugPrint|NSLog|os_log|log|dump)$|(^|\.)_?log(ger)?\b/i.test(name);

const swift = {
  name: "Swift",
  extension: ".swift",
  grammar: "tree-sitter-swift.wasm",
  closure: "lambda_literal",
  blocks: new Set(["statements"]),
  loops: new Set(["for_statement", "while_statement", "repeat_while_statement"]),
  units: new Set(["function_declaration", "init_declaration", "deinit_declaration", "subscript_declaration", "computed_property"]),
  types: new Set(["class_declaration", "protocol_declaration"]),

  /** Rewrite what the grammar cannot read. Line numbers must stay the same. */
  prepare: (s) => s
    .replace(/(?<!\bfor\s)(?<!\btry\s)\bawait\s(?=[\w.(\s])/g, "")
    .replace(/(?<!\bfor\s)\btry\s+await\s/g, "try ")
    .replace(/(?<=\b(?:switch|in)\s+)try\s/g, "")
    .replace(/(?<=[\s(={[!])unsafe\s(?=[\w.($&[])/g, "")
    .replace(/(?<=[\s:])(?:sending|consuming|borrowing)\s(?=[\w(])/g, "")
    .replace(/(?<=[=(,]\s?)(?:copy|consume)\s(?=[a-z_])/g, "")
    .replace(/@_?lifetime\([^()\n]*\)/g, "")
    .replace(/#_sourceLocation/g, "_sourceLocation")
    .replace(/(\bas\?\s+[\w.<>[\]: ]+?)\s\?\?(?=\s)/g, "$1 ||")       // read as the type "T??"
    .replace(/^(\s*)<(?=\s)/gm, "$1<="),                              // a line that starts with <

  describe(node) {
    if (node.type === "computed_property") {
      const owner = node.parent;
      if (owner?.type !== "property_declaration") return null;
      return { name: owner.part("name")?.compact ?? "<property>", kind: "getter", body: node, params: [], returns: "" };
    }
    const body = node.part("body") ?? node.kid("computed_property");
    if (!body) return null;
    const params = [];
    node.kids.forEach((k, i) => {
      if (k.type !== "parameter") return;
      const [label, inner] = [k.part("external_name"), k.kids.filter((c) => c.type === "simple_identifier").at(-1)];
      const colon = k.kids.findIndex((c) => c.type === ":");
      params.push({
        name: inner?.text ?? "_",
        label: label?.text ?? inner?.text ?? "_",
        type: typeText(k.kids.slice(colon + 1)),
        optional: node.kids[i + 1]?.type === "=" || /\.\.\.$/.test(k.compact),
      });
    });
    const arrow = node.kids.findIndex((k) => k.type === "->");
    return {
      name: node.type === "function_declaration" ? node.part("name")?.text ?? "?" : node.type.replace("_declaration", ""),
      kind: "function", body, params, returns: arrow < 0 ? "" : node.kids[arrow + 1]?.compact ?? "",
    };
  },

  typeName: (node) => (node.part("name")?.compact ?? "").replace(/<.*$/, ""),

  call(node) {
    const suffix = node.type === "call_expression" ? node.kid("call_suffix") : null;
    if (!suffix) return null;
    const args = suffix.kid("value_arguments");
    const callee = node.kids[0];
    const index = args?.kids[0]?.type === "[";
    return {
      node, callee, index,
      args: (args?.kids ?? []).filter((k) => k.type === "value_argument")
        .map((k) => ({ label: k.part("name")?.compact ?? "_", value: k.part("value") ?? k })),
      trailing: suffix.kids.filter((k) => k.type === "lambda_literal"),
      computed: !index && isIndexed(callee),
      stored: node.kids.some((k) => k.type === "?") || callee.type === "postfix_expression",   // f?(x), f!(x)
    };
  },

  assigned: (node) => (node.type === "assignment" ? node.part("target")?.compact ?? null : null),

  exits: (node) => (node.type === "control_transfer_statement" ? node.kids[0]?.text ?? null : null),

  loop(node) {
    const open = node.kids.findIndex((k) => k.type === "{");
    const body = node.kid("statements");
    if (node.type === "for_statement") {
      const at = node.kids.findIndex((k) => k.type === "in");
      return { body, over: node.kids[at + 1], stream: node.kids.some((k) => k.type === "await") };
    }
    const from = node.kids.findLastIndex((k) => k.type === "while") + 1;
    const cond = node.type === "while_statement" ? node.kids.slice(from, open) : node.kids.slice(from);
    return { body, cond: tokens(...cond) };
  },

  /** Statements whose value nobody uses. */
  isStatement: (node) => node.parent?.type === "statements" || node.parent?.type === "source_file",
};

const dart = {
  name: "Dart",
  extension: ".dart",
  grammar: "tree-sitter-dart_orchard.wasm",
  closure: "function_expression",
  blocks: new Set(["block"]),
  loops: new Set(["for_statement", "while_statement", "do_statement"]),
  units: new Set(["function_declaration", "method_declaration", "local_function_declaration", "declaration"]),
  types: new Set(["class_definition", "mixin_declaration", "extension_declaration", "enum_declaration", "extension_type_declaration"]),

  prepare: (s) => s
    .replace(/(?<=[\w\])])!\(/g, "!.call(")
    .replace(/^((?:(?:abstract|sealed|base|final|interface|mixin)\s+)*class\s[^{};()=]*);/gm, "$1{}"),

  describe(node) {
    const signature = node.part("signature") ?? node.kid("lambda_expression")?.part("parameters")
      ?? (node.type === "declaration" ? node.kid("constructor_signature", "constant_constructor_signature") && node : null);
    if (!signature) return null;
    const body = node.part("body") ?? node.kid("lambda_expression")?.part("body")
      ?? ([...walk(node)].some((n) => n.type === "assertion") ? node.kid("initializers") : null);
    if (!body) return null;                     // abstract, external or a plain constructor
    const all = [signature, ...walk(signature, (n) => n.type === "formal_parameter_list" || n.type === "initializers")];
    const inner = all.find((n) => /_signature$/.test(n.type) && n.type !== "method_signature") ?? signature;
    const list = inner.kids.findIndex((k) => k.type === "formal_parameter_list");
    const before = list < 0 ? inner.kids : inner.kids.slice(0, list);
    const names = before.filter((k) => k.type === "identifier" || k.type === "binary_operator").map((k) => k.compact);
    const isConstructor = /constructor/.test(inner.type);
    const params = [];
    for (const p of list < 0 ? [] : walk(inner.kids[list], (n) => n.type === "formal_parameter")) {
      if (p.type !== "formal_parameter" || p.kid("constructor_param", "super_formal_parameter")) continue;
      const name = p.part("name") ?? p.kids.filter((k) => k.type === "identifier").at(-1);
      if (name) params.push({ name: name.text, type: typeText(p.kids.filter((k) => k !== name)) });
    }
    return {
      name: isConstructor ? names.join(".") : names.at(-1) ?? "?",
      kind: /getter/.test(inner.type) ? "getter" : "function",
      body, params, isConstructor,
      returns: isConstructor ? "" : typeText(before.filter((k) => /type|void/.test(k.type) && k.type !== "type_parameters")),
      isAsync: body.kids.some((k) => /^(a?sync\*?|async)$/.test(k.type)),
    };
  },

  typeName: (node) => (node.part("name") ?? node.kid("identifier"))?.text ?? "",

  call(node) {
    if (node.type === "new_expression" || node.type === "const_object_expression") {
      const type = node.kid("type_identifier");
      return type && { node, callee: type, index: false, computed: false, trailing: [], args: this.arguments(node) };
    }
    if (node.type !== "method_invocation") return null;
    const callee = node.part("function") ?? node.kids[0];
    const target = callee.compact.replace(/[?!]*\.call$/, "");
    return { node, callee, index: false, computed: /\][?!]*$/.test(target), trailing: [], args: this.arguments(node) };
  },

  arguments(node) {
    const list = [...walk(node, (n) => n.type === "arguments" || n === node.part("function"))].find((n) => n.type === "arguments");
    return (list?.kids ?? []).filter((k) => k.type === "argument" || k.type === "named_argument")
      .map((k) => ({ label: k.kid("label")?.kids[0]?.text ?? "_", value: k.kids.at(-1) }));
  },

  assigned(node) {
    if (node.type === "assignment_expression") return node.part("left")?.compact ?? null;
    if (/^(postfix|unary)_expression$/.test(node.type) && [...walk(node)].some((n) => n.type === "increment_operator")) {
      return node.kids.find((k) => k.type === "assignable_expression")?.compact ?? node.compact.replace(/\+\+|--/g, "");
    }
    return null;
  },

  exits(node) {
    const kind = /^(break|continue|return)_statement$/.exec(node.type)?.[1];
    return kind ?? (/^(throw|rethrow)_expression$/.test(node.type) ? "throw" : null);
  },

  loop(node) {
    const body = node.part("body");
    const parts = node.kid("for_loop_parts");
    if (!parts) return { body, cond: tokens(node.part("condition")).slice(1, -1) };
    if (parts.kids.some((k) => k.type === "in")) {
      return { body, over: parts.part("value"), stream: node.kids.some((k) => k.type === "await") };
    }
    return { body, cond: tokens(parts.part("condition")), init: tokens(parts.part("init")), update: parts.kids.filter((k) => k.field === "update") };
  },

  isStatement: (node) => node.parent?.type === "expression_statement",
};

/** True for x[k], x[k]! and x[k]? in Swift: calling that calls something chosen at run time. */
function isIndexed(node) {
  let n = node;
  while (n?.type === "postfix_expression") n = n.kids[0];
  return n?.type === "call_expression" && n.kid("call_suffix")?.kid("value_arguments")?.kids[0]?.type === "[";
}

// ---------------------------------------------------------------- files and functions

class Unit {
  constructor(file, node, facts, group, parent) {
    Object.assign(this, facts, { file, node, group, parent, row: node.row, endRow: node.endRow });
    if (node.type === "computed_property") this.row = node.parent.row;
    this.label = group && this.name !== group ? `${group}.${this.name}` : this.name;
    this.inner = new Map();
    this.locals = new Set((facts.params ?? []).map((p) => p.name));
  }

  /** Nodes of this function, closures included, named inner functions left out. */
  get nodes() {
    const { lang, units } = this.file;
    this.cache ??= [...walk(this.body, (n) => units.has(n) || lang.types.has(n.type))]
      .filter((n) => !units.has(n) && !lang.types.has(n.type));
    return this.cache;
  }

  get calls() {
    this.callCache ??= this.nodes.map((n) => this.file.lang.call(n)).filter((c) => c && !c.index).map((c) => named(c));
    return this.callCache;
  }

  get text() { return this.body.text; }
}

/** Add the plain names of a call: full ("a.b.c", "" if not plain) and last ("c"). */
function named(call) {
  let name = call.callee.compact.replace(/[?!]/g, "").replace(/\.call$/, "");
  const cascade = call.node.parent?.type.endsWith("cascade_section") ? call.node.parent.parent.part("target") : null;
  if (cascade) name = `${cascade.compact}.${name}`;
  return { ...call, name: /^[\w$.]+$/.test(name) ? name : "", last: /([\w$]+)$/.exec(name)?.[1] ?? "", text: name };
}

class SourceFile {
  constructor(name, lang, language) {
    this.name = name;
    this.lang = lang;
    this.isTest = TEST_FILE.test(name.split(path.sep).join("/"));
    this.source = lang.prepare(fs.readFileSync(name, "utf8").replace(/\r\n/g, "\n"));
    this.comments = [];
    const parser = new Parser();
    parser.setLanguage(language);
    const tree = parser.parse(this.source);
    this.root = copyTree(tree.rootNode, this);
    tree.delete();
    parser.delete();
    this.units = new Map();
    this.unread = [];
    this.constants = new Set();
    this.collect();
    this.top = new Unit(this, this.root, { name: "<top level>", kind: "top", body: this.root, params: [], returns: "" }, null, null);
  }

  collect() {
    const { lang } = this;
    const todo = [[this.root, null, null]];
    while (todo.length > 0) {
      const [node, group, unit] = todo.pop();
      let [nextGroup, nextUnit] = [group, unit];
      // Labels (Dart) and #if lines (Swift) are errors to the grammar, but are checked by other means.
      if (node.type === "ERROR" && !/^\w+:$|^#(if|elseif|else|endif|error|warning)/.test(node.compact)) {
        this.unread.push([node.row, node.endRow]);
      }
      if (lang.types.has(node.type)) {
        nextGroup = lang.typeName(node);
        nextUnit = null;
      } else if (lang.units.has(node.type)) {
        const facts = lang.describe(node);
        if (facts) {
          nextUnit = new Unit(this, node, facts, group, unit);
          this.units.set(node, nextUnit);
          if (unit) unit.inner.set(facts.name, nextUnit);
        }
      }
      if (unit) localNames(node).forEach((n) => unit.locals.add(n));
      constantNames(node).forEach((n) => this.constants.add(n));
      for (const kid of node.kids) todo.push([kid, nextGroup, nextUnit]);
    }
  }

  get codeRows() {
    if (!this.rows) {
      this.rows = new Set();
      for (const n of walk(this.root)) {
        if (n.kids.length === 0 || isString(n)) for (let r = n.row; r <= n.endRow; r += 1) this.rows.add(r);
      }
    }
    return this.rows;
  }

  hasComment(from, to) {
    return this.comments.some((c) => c.row <= to && c.endRow >= from);
  }
}

function localNames(node) {
  if (node.type === "property_declaration") return [node.part("name")?.compact ?? ""];
  if (node.type === "initialized_variable_definition") return node.kids.filter((k) => k.field === "name").map((k) => k.text);
  if (node.type === "lambda_parameter") return node.kids.filter((k) => k.field === "name").map((k) => k.text);
  return [];
}

/** Names that hold a fixed number: let x = 5 in Swift, const x = 5 in Dart. */
function constantNames(node) {
  const isNumber = (value) => value.length > 0 && value.some((t) => /^\d/.test(t))
    && value.every((t) => /^[\d][\w.]*$|^[-+*/()]$|^(Duration|days|hours|minutes|seconds|milliseconds|microseconds|const|:|,|TimeInterval|Double|Int)$/.test(t));
  if (node.type === "property_declaration" && node.kid("value_binding_pattern")?.text === "let") {
    return isNumber(tokens(node.part("value"))) ? [node.part("name").compact] : [];
  }
  if (node.type === "static_final_declaration" || node.type === "initialized_variable_definition") {
    const at = node.kids.findIndex((k) => k.type === "=");
    const isConst = node.type === "static_final_declaration" || node.kids.some((k) => /const|final/.test(k.type));
    return at > 0 && isConst && isNumber(tokens(...node.kids.slice(at + 1))) ? [node.kids[at - 1].text] : [];
  }
  return [];
}

class Project {
  /** All files of one language: Swift and Dart code calls across files, often without an import. */
  constructor(files) {
    this.files = files;
    this.functions = new Map();     // "name" or "Type.name" -> units
    this.constants = new Set();
    for (const file of files) {
      file.constants.forEach((c) => this.constants.add(c));
      for (const unit of file.units.values()) {
        if (unit.parent) continue;
        const key = unit.group && !unit.isConstructor ? `${unit.group}.${unit.name}` : unit.name;
        this.functions.set(key, [...(this.functions.get(key) ?? []), unit]);
      }
    }
  }

  mentions(pattern) { return this.files.some((f) => pattern.test(f.source)); }
}

// ---------------------------------------------------------------- report

class Report {
  items = new Map();
  notes = [];
  collectionLoops = 0;
  unresolved = 0;
  overloaded = 0;

  add(rule, level, file, row, message) {
    this.items.set(`${file.name}\0${row}\0${rule}\0${level}\0${message}`, { file: file.name, row, rule, level, message });
  }

  violation(rule, node, message) { this.add(rule, "VIOLATION", node.file, node.row, message); }

  review(rule, node, message) { this.add(rule, "REVIEW", node.file, node.row, message); }

  /** Violation, or review when a comment next to the code explains it. */
  unlessExplained(rule, node, message) {
    const explained = node.file.hasComment(node.row - 1, node.endRow);
    this[explained ? "review" : "violation"](rule, node, message);
  }
}

const short = (node, max = 50) => node.text.replace(/\s+/g, " ").slice(0, max);

// ---------------------------------------------------------------- rule 1

/** Whether a call can mean this function: Swift tells overloads apart by argument labels. */
function fits(unit, call) {
  if (unit.file.lang !== swift) return true;
  const labels = call.args.map((a) => a.label);
  let next = 0, missing = 0;
  for (const p of unit.params) {
    if (next < labels.length && labels[next] === p.label) next += 1;
    else if (!p.optional) missing += 1;
  }
  return next === labels.length && missing <= call.trailing.length;
}

/** The unit a call goes to, when that is certain from names alone. */
function resolve(project, unit, call, report) {
  const parts = call.name.split(".");
  if (!call.name || call.computed || call.stored || parts.length > 2) return null;
  let found = [];
  if (parts.length === 1) {
    for (let u = unit; u; u = u.parent) {
      if (u.inner.has(parts[0])) return u.inner.get(parts[0]);
      if (u.locals.has(parts[0])) return null;
    }
    found = (unit.group && project.functions.get(`${unit.group}.${parts[0]}`)) || project.functions.get(parts[0]) || [];
  } else if (/^(self|this|Self)$/.test(parts[0])) {
    found = project.functions.get(`${unit.group}.${parts[1]}`) ?? [];
  } else if (/^[A-Z_]/.test(parts[0])) {
    found = project.functions.get(call.name) ?? [];
  }
  const overloads = found.length;
  found = found.filter((u) => fits(u, call));
  if (found.length > 1) {
    const here = found.filter((u) => u.file === unit.file);
    if (unit.file.lang === dart && here.length === 1) return here[0];
    if (report) report.overloaded += 1;
    return null;
  }
  // Swift also tells overloads apart by type, which cannot be seen here.
  if (found[0] === unit && unit.name === "init" && unit.params.every((p) => p.optional)) return null;   // the type's own init()
  if (found[0] === unit && overloads > 1 && report) {
    report.review(1, call.node, `${unit.label} calls itself or an overload with the same labels`);
    return null;
  }
  return found[0] ?? null;
}

/** True if the call sits in a closure that may run after the function has returned. */
function runsLater(unit, node) {
  const { lang } = unit.file;
  for (let n = node.parent; n && n !== unit.body; n = n.parent) {
    if (n.type !== lang.closure) continue;
    let owner = n.parent;
    while (owner && owner !== unit.body && !lang.call(owner)) owner = owner.parent;
    const call = owner && owner !== unit.body ? named(lang.call(owner)) : null;
    if (!call || !RUNS_NOW.has(call.last)) return true;
  }
  return false;
}

/** Groups of functions that call each other in a circle (strongly connected components, iterative). */
function circles(units, graph) {
  const index = new Map(), low = new Map(), onStack = new Set(), stack = [], groups = [];
  for (const root of units) {
    const work = index.has(root) ? [] : [{ unit: root, next: [...graph.get(root)], at: 0 }];
    while (work.length > 0) {
      const frame = work.at(-1);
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
      const parent = work.at(-1)?.unit;
      if (parent) low.set(parent, Math.min(low.get(parent), low.get(unit)));
      if (low.get(unit) !== index.get(unit)) continue;
      const group = stack.splice(stack.indexOf(unit));
      group.forEach((u) => onStack.delete(u));
      if (group.length > 1 || graph.get(unit).has(unit)) groups.push(group);
    }
  }
  return groups;
}

function checkRecursion(project, units, report) {
  const now = new Map(units.map((u) => [u, new Set()]));
  const ever = new Map(units.map((u) => [u, new Set()]));
  for (const unit of units) {
    for (const call of unit.calls) {
      const target = resolve(project, unit, call, report);
      if (!target || !now.has(target)) continue;
      ever.get(unit).add(target);
      if (!runsLater(unit, call.node)) now.get(unit).add(target);
    }
  }
  const direct = circles(units, now);
  const known = new Set(direct.flat());
  for (const group of direct) {
    const kind = group.length > 1 ? "indirect recursion between" : "direct recursion in";
    report.add(1, "VIOLATION", group[0].file, group[0].row, `${kind} ${group.map((u) => u.label).join(", ")}`);
  }
  for (const group of circles(units, ever)) {
    if (group.some((u) => known.has(u))) continue;
    report.add(2, "REVIEW", group[0].file, group[0].row,
      `${group.map((u) => u.label).join(", ")}: starts itself again from a closure, confirm a limit`);
  }
}

function checkJumps(unit, report) {
  const { lang } = unit.file;
  for (const node of unit.nodes) {
    if (node.type === "statement_label" || (node.type === "ERROR" && /^\w+:$/.test(node.compact))) {
      report.violation(1, node, `label '${node.compact.slice(0, -1)}': works as a goto`);
    } else if (/^(do|try)_statement$/.test(node.type) && node.kids.some((k) => /catch|^on$/.test(k.type))) {
      const body = lang === swift ? node.kid("statements") : node.part("body");
      for (const n of body ? walk(body, (k) => k.type === lang.closure) : []) {
        if (lang.exits(n) === "throw" && n.type !== "rethrow_expression") {
          report.review(1, n, "throw caught in the same function: works as a goto");
        }
      }
    }
  }
  for (const call of unit.calls) {
    if (/^_?exit$/.test(call.name) && unit.name !== "main" && unit.kind !== "top" && !unit.file.isTest) {
      report.review(1, call.node, `${call.name}() outside main: return an error instead`);
    }
    if (/^(Timer|Future\.delayed|.*asyncAfter|Timer\.scheduledTimer)$/.test(call.name)
        && call.args.some((a) => a.value.compact === unit.name)) {
      report.review(2, call.node, `${unit.label} schedules itself again: confirm a limit on the number of runs`);
    }
  }
}

// ---------------------------------------------------------------- rule 2

function isConstant(project, list) {
  let seen = false;
  for (let i = 0; i < list.length; i += 1) {
    const t = list[i];
    if (/^\d/.test(t) || project.constants.has(t) || /^[A-Z][A-Z0-9_]+$/.test(t)) seen = true;
    else if (!(/^[-+*/().]$/.test(t) || (/^\w+$/.test(t) && list[i + 1] === "."))) return false;
  }
  return seen;
}

/** The name a statement assigns to, for the plain statements of a block. */
const topAssignments = (lang, body) => (body?.kids ?? [])
  .flatMap((s) => (s.type === "expression_statement" ? s.kids : [s])).map((s) => lang.assigned(s)).filter(Boolean);

function leavesLoop(lang, body) {
  const todo = (body?.kids ?? []).map((n) => [n, false]);
  while (todo.length > 0) {
    const [node, nested] = todo.pop();
    const exit = lang.exits(node);
    if (exit === "return" || exit === "throw") return true;
    if (exit === "break" && (!nested || node.kids.some((k) => /identifier/.test(k.type)))) return true;
    if (node.type === lang.closure) continue;
    const deeper = nested || lang.loops.has(node.type) || /^switch_statement$/.test(node.type);
    for (const kid of node.kids) todo.push([kid, deeper]);
  }
  return false;
}

function whyUnbounded(project, lang, loop) {
  if (splitTop(loop.cond, ["||"]).length > 1) return "condition has ||, so no single bound ends the loop";
  let reason = "no comparison with a constant upper bound in the condition";
  const inBody = topAssignments(lang, loop.body);
  const everywhere = loop.body ? [...walk(loop.body)].map((n) => lang.assigned(n)).filter(Boolean) : [];
  const skips = loop.body && [...walk(loop.body)].some((n) => lang.exits(n) === "continue");
  const inUpdate = (loop.update ?? []).flatMap((n) => [n, ...walk(n)]).map((n) => lang.assigned(n)).filter(Boolean);
  for (const part of splitTop(loop.cond, ["&&", ","])) {
    const at = part.findIndex((t) => /^[<>]=?$/.test(t));
    if (at < 1) continue;
    let [left, right, up] = [part.slice(0, at), part.slice(at + 1), part[at].startsWith("<")];
    if (isConstant(project, left)) [left, right, up] = [right, left, !up];
    const isLength = /^(count|length)$/.test(right.at(-1)) && right.length > 1;
    if (!isConstant(project, right) && !isLength) continue;
    const name = left.join("");
    if (inUpdate.includes(name) && everywhere.includes(name)) {
      reason = `'${name}' is also changed inside the loop body`;
    } else if (!inUpdate.includes(name) && (skips || !inBody.includes(name))) {
      reason = `cannot see '${name}' advance on every iteration`;
    } else if (!up) {
      reason = `counts down, so the start value of '${name}' is the bound: confirm it is limited`;
    } else {
      return isLength ? "collection" : null;
    }
  }
  return reason;
}

/** "fixed", "collection" or the reason a for-in loop needs a look. */
function sourceKind(project, lang, node) {
  const list = tokens(node);
  const range = splitTop(list, ["..<", "..."]);
  if (range.length === 2 && list.length > 2) {
    if (isConstant(project, range[1])) return "fixed";
    if (/^(count|endIndex)$/.test(range[1].at(-1))) return "collection";
    return `${short(node)}: the limit is not a visible constant`;
  }
  if (/literal$/.test(node.type)) return "fixed";
  const call = lang.call(node);
  if (!call || call.index) return /await|^try/.test(node.type) ? `loops over ${short(node)}: confirm it is finite and limited` : "collection";
  const { last, args } = named(call);
  if (last === "stride" && args.every((a) => isConstant(project, tokens(a.value)))) return "fixed";
  return IN_MEMORY.has(last) ? "collection" : `loops over ${short(node)}: confirm it is finite and limited`;
}

function checkLoops(project, unit, report) {
  const { lang } = unit.file;
  for (const node of unit.nodes) {
    if (!lang.loops.has(node.type)) continue;
    const loop = lang.loop(node);
    if (loop.stream) {
      report.review(2, node, "loops over a stream: confirm it has an end and a time limit");
    } else if (loop.over) {
      const kind = sourceKind(project, lang, loop.over);
      if (kind === "collection") report.collectionLoops += 1;
      else if (kind !== "fixed") report.review(2, node, kind);
      const box = loop.over.compact;
      for (const n of loop.body ? walk(loop.body) : []) {
        const call = lang.call(n);
        const changed = call && !call.index ? named(call) : null;
        if (changed && RESIZERS.has(changed.last) && changed.name === `${box}.${changed.last}`) {
          // Swift loops over a copy, so there the loop itself is safe.
          report[lang === dart ? "violation" : "review"](2, n, `changes '${box}' while looping over it`);
        }
      }
    } else if (loop.cond && (loop.cond.length === 0 || loop.cond.join("") === "true")) {
      if (leavesLoop(lang, loop.body)) report.violation(2, node, "endless loop with an exit: no upper bound");
      else report.review(2, node, "endless loop: allowed only if meant never to end (service)");
    } else if (loop.cond) {
      const reason = whyUnbounded(project, lang, loop);
      if (reason === "collection") report.collectionLoops += 1;
      else if (reason) report.review(2, node, `bound not shown: ${reason}`);
    }
  }
}

const SWIFT_REQUEST = /^(data|upload|download|bytes|dataTask|uploadTask|downloadTask)$/;
const DART_REQUEST = /(^|\.)_?(http|client|httpClient|dio)\.(get|post|put|patch|delete|head|read|readBytes|send|getUrl|postUrl|request|fetch)$/i;
const isRequest = (lang, call) => (lang === swift ? SWIFT_REQUEST.test(call.last) && /session/i.test(call.text) : DART_REQUEST.test(call.name));

function checkWaits(project, unit, report) {
  const { file } = unit;
  for (const call of unit.calls) {
    if (isRequest(file.lang, call)) {
      if (file.lang === swift) {
        if (/URLSession\.shared/.test(call.text) || !project.mentions(/timeoutIntervalForResource/)) {
          report.review(2, call.node, `${call.last}(): no total time limit (timeoutIntervalForResource, default 7 days)`);
        }
      } else if (!/\.timeout\s*\(/.test(unit.text) && !(/dio/i.test(call.name) && project.mentions(/receiveTimeout/))) {
        report.review(2, call.node, `${call.name}() without .timeout(...) has no time limit here`);
      }
    } else if (call.last === "wait" && file.lang === swift && call.args.length === 0) {
      const add = /sem|group|latch/i.test(call.text) ? "violation" : "review";
      report[add](2, call.node, `${call.text}() without a timeout can wait for ever`);
    } else if (call.last === "waitUntilExit") {
      report.review(2, call.node, "waitUntilExit() has no time limit");
    } else if (/^(Timer|Stream)\.periodic$/.test(call.name) && !/\.cancel\s*\(|\.take\s*\(/.test(file.source)) {
      report.review(2, call.node, `${call.name}() is never cancelled in this file`);
    }
  }
}

// ---------------------------------------------------------------- rules 3 to 6

/** Variables that live as long as the program: {name, node, mutable}. */
function sharedVariables(file) {
  const found = [];
  if (file.lang === swift) {
    for (const node of walk(file.root, (n) => file.units.has(n))) {
      if (node.type !== "property_declaration" || node.part("computed_value")) continue;
      const words = tokens(node.kid("modifiers"));
      const isStatic = words.includes("static") || (words.includes("class") && !words.includes("final"));
      if (!(isStatic || node.parent === file.root) || words.includes("TaskLocal")) continue;
      found.push({ name: node.part("name")?.compact ?? "?", node, mutable: node.kid("value_binding_pattern")?.text === "var" });
    }
    return found;
  }
  for (const list of walk(file.root, (n) => file.units.has(n))) {
    if (!/^(initialized_identifier_list|static_final_declaration_list)$/.test(list.type)) continue;
    const siblings = list.parent.kids;
    const at = siblings.indexOf(list);
    const from = siblings.slice(0, at).findLastIndex((k) => k.type === ";" || k.kids.some((c) => c.type === "{")) + 1;
    const words = siblings.slice(from, at).map((k) => k.text);
    if (list.parent !== file.root && !words.includes("static")) continue;
    for (const item of list.kids.filter((k) => /initialized_identifier|static_final_declaration/.test(k.type))) {
      found.push({ name: item.kid("identifier")?.text ?? "?", node: item, mutable: !words.some((w) => w === "final" || w === "const") });
    }
  }
  return found;
}

function checkSharedState(file, report) {
  const shared = sharedVariables(file);
  for (const v of shared.filter((s) => s.mutable)) {
    // In a file that was read only in part, a property can look global because its type was not recognised.
    const sure = v.node.parent !== file.root || file.unread.length === 0;
    report[sure ? "violation" : "review"](6, v.node, `'${v.name}' is a global or static variable that anything can change`);
  }
  const names = new Set(shared.map((v) => v.name));
  for (const unit of file.units.values()) {
    for (const call of unit.calls) {
      const owner = call.name.split(".").slice(0, -1);
      if (GROWERS.has(call.last) && names.has(owner.at(-1)) && !unit.locals.has(owner.at(-1))) {
        report.review(3, call.node, `shared '${owner.at(-1)}' can grow in ${unit.label}: confirm a limit`);
      }
    }
    for (const node of unit.nodes) {
      const target = /^(?:\w+\.)*(\w+)\[/.exec(file.lang.assigned(node) ?? "")?.[1];
      if (target && names.has(target) && !unit.locals.has(target)) {
        report.review(3, node, `shared '${target}' can grow in ${unit.label}: confirm a limit`);
      }
    }
  }
}

function checkMemory(unit, report) {
  const { file } = unit;
  for (const call of unit.calls) {
    const { name, last, node } = call;
    if (file.lang === swift) {
      if (/^(malloc|calloc|realloc|free)$/.test(name) || (last === "allocate" && /Unsafe/.test(call.text))) {
        report.violation(3, node, `${last}() manages memory by hand`);
      } else if (/^(Data|String|NSData|NSString)$/.test(name) && /^contentsOf/.test(call.args[0]?.label ?? "")) {
        report.review(3, node, `${name}(contentsOf:) loads everything and blocks: confirm a size limit and a local file`);
      } else if (name === "NSCache" && !/countLimit|totalCostLimit/.test(file.source)) {
        report.review(3, node, "NSCache without countLimit or totalCostLimit");
      }
      continue;
    }
    if (/^readAs(String|Bytes|Lines)(Sync)?$/.test(last)) {
      report.review(3, node, `${last}() loads the whole file: confirm a size limit`);
    } else if (last === "listen" && dart.isStatement(node) && !/\.addListener$/.test(name)) {
      report.review(3, node, "listen() result not kept: the subscription can never be cancelled");
    } else if (/^(StreamController(\.broadcast)?|\w*(Animation|TextEditing|Scroll|Page|Tab)Controller|FocusNode)$/.test(name)
        && !/\.(close|dispose)\s*\(/.test(file.source)) {
      report.review(3, node, `${name} is never closed or disposed in this file`);
    }
  }
}

function checkLength(unit, report) {
  const { file } = unit;
  if (unit.kind === "top") return;
  let size = 0;
  for (let r = unit.row; r <= unit.endRow; r += 1) size += file.codeRows.has(r) ? 1 : 0;
  const statements = unit.nodes.filter((n) => file.lang.blocks.has(n.parent?.type) && !/^[{}]$/.test(n.type)).length;
  size = Math.max(size, statements);
  if (size > MAX_LINES) report.add(4, "VIOLATION", file, unit.row, `${unit.label} is ${size} lines (limit ${MAX_LINES})`);
}

/** The block that runs when an if condition is true. */
const thenBlock = (node) => (node.file.lang === swift ? node.kid("statements") : node.part("consequence"));

/** Return the number of checks that count: guards that stop the function, and assert-style calls. */
function checkAssertions(unit, report) {
  const { lang, isTest } = unit.file;
  let count = 0;
  for (const node of unit.nodes) {
    if (node.type === "guard_statement") {
      const stop = node.kids.findIndex((k) => k.type === "else");
      if (!/^let(weak)?self(=self)?$/.test(tokens(...node.kids.slice(1, stop)).join(""))) count += 1;
    } else if (node.type === "if_statement") {
      let last = thenBlock(node);
      if (last && last.type !== "expression_statement") last = last.kids.filter((k) => !/^[{};]$/.test(k.type)).at(-1);
      const thrown = last && (lang.exits(last) ?? (last.type === "expression_statement" ? lang.exits(last.kids[0]) : null));
      if (thrown === "throw") count += 1;
    } else if (node.type === "assertion") {
      const words = tokens(node.kid("assertion_arguments")).slice(1, -1);
      if (/^(true|false)(,|$)/.test(words.join(""))) report.violation(5, node, "assertion can never change outcome");
      else count += 1;
      if (!isTest) report.review(5, node, "assert is ignored in release builds: use a guard that throws");
    }
  }
  for (const call of unit.calls) {
    if (/^(fatalError|preconditionFailure|assertionFailure)$/.test(call.name)) {
      report.review(5, call.node, `${call.name}() stops the program: no recovery`);
      continue;
    }
    if (!(CHECK_CALL.test(call.name) || /^(RangeError|ArgumentError)\.check/.test(call.name))) continue;
    const first = call.args[0] ? tokens(call.args[0].value).join("") : "";
    if (/^(true|false)$/.test(first) && !/^(expect|XCT)/.test(call.name)) {
      report.violation(5, call.node, "assertion can never change outcome");
      continue;
    }
    count += 1;
    if (lang === swift && !isTest && call.name === "assert") {
      report.review(5, call.node, "assert is removed from release builds: use guard with throw");
    } else if (call.name === "precondition" && !isTest) {
      report.review(5, call.node, "precondition stops the program: no recovery");
    }
    if (call.args.some((a) => [a.value, ...walk(a.value)].some((n) => lang.assigned(n)))) {
      report.violation(5, call.node, "side effect inside an assertion");
    }
  }
  count += unit.nodes.filter((n) => n.type === "macro_invocation" && /^#(expect|require)/.test(n.compact)).length;
  return count;
}

// ---------------------------------------------------------------- rule 7

function checkCatch(node, block, broad, report) {
  const { lang } = node.file;
  const statements = (block?.kids ?? []).filter((k) => !/^[{}]$/.test(k.type));
  if (statements.length === 0) {
    report.unlessExplained(7, node, "error is caught and ignored");
    return;
  }
  const inner = [...walk(block)];
  if (inner.some((n) => /^(return|throw)$/.test(lang.exits(n) ?? ""))) return;
  const calls = statements.map((s) => lang.call(s.type === "expression_statement" ? s.kids[0] : s)).map((c) => (c ? named(c) : null));
  if (calls.every((c) => c && isLogging(c.name || c.text))) {
    report.review(7, node, "error is only logged: confirm the caller learns of it");
  } else if (broad) {
    report.review(7, node, "catches every error: confirm the caller learns of it");
  }
}

function checkErrors(unit, report) {
  const { lang } = unit.file;
  for (const node of unit.nodes) {
    if (node.type === "catch_block") {
      checkCatch(node, node.kid("statements"), false, report);
    } else if (node.type === "try_statement") {
      node.kids.forEach((k, i) => {
        if (k.type !== "block" || k.field === "body") return;
        const from = node.kids.slice(0, i).findLastIndex((p) => p.type === "block") + 1;
        const head = node.kids.slice(from, i);
        checkCatch(head[0] ?? k, k, !head.some((h) => h.type === "on"), report);
      });
    } else if (node.type === "try_expression") {
      const mark = node.kid("try_operator")?.compact;
      const dropped = lang.isStatement(node) || (node.parent.type === "assignment" && node.parent.part("target")?.compact === "_");
      if (mark === "try!") report.violation(7, node, "try! stops the program on any error");
      else if (mark === "try?" && dropped) report.unlessExplained(7, node, "try? with an unused result: the error is lost");
      else if (mark === "try?") report.review(7, node, "try? drops the reason for the error: confirm nil is handled");
    } else if (node.type === "assignment" && node.part("target")?.compact === "_" && lang === swift
        && node.part("result")?.type !== "try_expression" && !unit.file.hasComment(node.row - 1, node.endRow)) {
      report.review(7, node, "result thrown away with _ =: add a comment saying why it does not matter");
    }
  }
}

const isEmptyClosure = (node) => node?.type === "function_expression" && /[{]}$/.test(node.compact);

function checkDroppedWork(project, unit, report) {
  const { file } = unit;
  for (const call of unit.calls) {
    const { node, name, last } = call;
    if (/^Task(\.detached)?$/.test(name) && swift.isStatement(node)) {
      const body = call.trailing[0] ?? call.args.at(-1)?.value;
      const loose = body && [...walk(body, (n) => n.type === "do_statement" && n.kid("catch_block") !== null)]
        .find((n) => n.type === "try_expression" && n.kid("try_operator")?.compact === "try");
      if (loose) report.violation(7, loose, "error inside Task { } is lost: nobody reads the result");
    }
    if (file.lang !== dart) continue;
    if (last === "catchError" && isEmptyClosure(call.args[0]?.value)) {
      report.unlessExplained(7, node, ".catchError() ignores the error");
    } else if (last === "forEach" && call.args[0]?.value.kid("function_expression_body")?.kid("async")) {
      report.violation(7, node, "forEach with an async function drops the futures: use for-in with await, or Future.wait");
    } else if (name === "unawaited" && !file.hasComment(node.row - 1, node.row)) {
      report.review(7, node, "unawaited(): add a comment saying why its errors do not matter");
    } else if (/\.then$/.test(call.text) && dart.isStatement(node) && !call.args.some((a) => a.label === "onError")) {
      report.violation(7, node, ".then() without catchError or await: its errors are lost");
    }
    const waited = node.parent.type === "await_expression" && node.parent.parent.parent?.type === "expression_statement";
    if (!dart.isStatement(node) && !waited) continue;
    const target = resolve(project, unit, call, null);
    if (!target || target.isConstructor || CHECK_CALL.test(target.name)) continue;
    const isFuture = /^Future/.test(target.returns);
    const carries = isFuture ? !/^Future(<void>)?$/.test(target.returns) : !/^(void|Never)?$/.test(target.returns);
    if (isFuture && !waited) report.violation(7, node, `${target.label}() is not awaited: its errors are lost`);
    else if (carries) report.violation(7, node, `return value of ${target.label}() ignored`);
  }
}

function checkHttpStatus(unit, report) {
  if (/statusCode|validateStatus|\.validate\(/.test(unit.text)) return;
  for (const call of unit.calls) {
    if (isRequest(unit.file.lang, call) && !/dio/i.test(call.name)) {
      report.review(7, call.node, `${call.last}() does not fail on HTTP 4xx or 5xx: statusCode not checked in ${unit.label}`);
      return;
    }
  }
}

/** Only types with values that can be wrong. Own types should make bad values impossible. */
const LOOSE_TYPE = /^(?:@\w+)*(?:U?Int\d*|int|double|num|Double|Float|CGFloat|String|Data|Any|dynamic|Object|\[.*\]|(?:Array|Dictionary|Set|List|Map|Iterable)<.*>|.*\?)$/;

function checkParams(unit, report) {
  if (unit.file.isTest || CHECK_CALL.test(unit.name) || unit.kind !== "function") return;
  const tested = new Set();
  const add = (...nodes) => tokens(...nodes).forEach((t) => tested.add(t));
  for (const n of unit.nodes) {
    if (n.type === "guard_statement") add(...n.kids.slice(0, n.kids.findIndex((k) => k.type === "else")));
    else if (/^(if|while|switch|repeat_while)_statement$|^switch_expression$|conditional_expression|ternary/.test(n.type)) {
      const end = n.kids.findIndex((k) => /^[{?]$/.test(k.type) || k.field === "consequence" || k.field === "body");
      add(...(end < 0 ? n.kids : n.kids.slice(0, end)));
    } else if (/^(comparison|equality|relational|conjunction|disjunction|logical_and|logical_or|nil_coalescing|if_null)_expression$|^assertion$/.test(n.type)) {
      add(n);
    }
  }
  for (const c of unit.calls) if (CHECK_CALL.test(c.last) || /Error\.check/.test(c.name)) add(...c.args.map((a) => a.value));
  const missing = unit.params.filter((p) => LOOSE_TYPE.test(p.type) && !p.name.startsWith("_") && !tested.has(p.name));
  if (missing.length > 0) {
    report.add(7, "REVIEW", unit.file, unit.row, `${unit.label}: parameter never tested: ${missing.map((p) => p.name).join(", ")}`);
  }
}

// ---------------------------------------------------------------- rules 8 to 10

const ENVIRONMENT = /\b(kIsWeb|kDebugMode|kReleaseMode|kProfileMode|defaultTargetPlatform|Platform\.(is\w+|operatingSystem)|\w+\.fromEnvironment)\b/;

/** Return the number of conditional compilation and platform branches. */
function checkDynamic(file, report) {
  let branches = 0;
  for (const node of walk(file.root)) {
    if (node.type === "configuration_uri") {
      branches += 1;
      report.review(8, node, "conditional import: each one doubles the versions to test");
    } else if (file.lang === dart && /^(if_statement|conditional_expression)$/.test(node.type)) {
      const end = node.kids.findIndex((k) => k.field === "consequence" || k.type === "?");
      if (ENVIRONMENT.test(node.kids.slice(0, end < 0 ? 1 : end).map((k) => k.compact).join(""))) {
        branches += 1;
        report.review(8, node, "platform or build-mode branch: justify it in a comment");
      }
    } else if (node.type === "operator_declaration") {
      report.review(8, node, "custom operator: a named function is easier to read and check");
    } else if (node.type === "attribute" && /^@(dynamicMemberLookup|dynamicCallable|attached|freestanding)/.test(node.compact)) {
      report.review(8, node, `${short(node, 30)}: the code that runs is not the code you see`);
    } else if (node.type === "uri" && /dart:mirrors/.test(node.text)) {
      report.violation(8, node, "dart:mirrors looks up code at run time");
    }
  }
  if (file.lang !== swift) return branches;
  file.source.split("\n").forEach((line, i) => {
    const m = /^\s*(#(?:if|elseif)\b.*?)\s*$/.exec(line);
    if (!m) return;
    branches += 1;
    report.add(8, "REVIEW", file, i + 1, `${m[1].slice(0, 40)}: justify it in a comment`);
  });
  return branches;
}

const RUNTIME_LOOKUP = /^(method_exchangeImplementations|class_\w+Method|objc_\w+|NSClassFromString|NSSelectorFromString|Function\.apply)$/;

function checkIndirection(unit, report) {
  const { lang } = unit.file;
  if (unit.name === "noSuchMethod") report.add(8, "REVIEW", unit.file, unit.row, "noSuchMethod hides wrong calls until run time");
  for (const call of unit.calls) {
    if (RUNTIME_LOOKUP.test(call.name)) report.violation(8, call.node, `${call.name}() looks up code at run time`);
    if (call.computed) {
      report.unresolved += 1;
      report.violation(9, call.node, `calls ${short(call.callee, 40).replace(/[?!]*\.call$/, "")}: target chosen at run time`);
    } else if (unit.params.some((p) => p.name === call.name && /->|Function|Callback$/.test(p.type))) {
      report.unresolved += 1;
      report.review(9, call.node, `calls '${call.name}', a function passed in`);
    } else if (/^(unsafeBitCast|unsafeDowncast)$/.test(call.name)) {
      report.violation(9, call.node, `${call.name}() turns off type checks`);
    } else if (/^withUnsafe|^Unmanaged\b|^withMemoryRebound$/.test(call.last)) {
      report.review(9, call.node, `${call.last}() works on raw memory: confirm the pointer does not escape`);
    }
  }
  if (unit.file.isTest) return;
  for (const node of unit.nodes) {
    if ((node.type === "bang" && node.parent.type === "postfix_expression") || node.type === "null_assertion_operator") {
      report.violation(9, node, `! on '${short(node.parent.kids[0], 30)}' stops the program when it is ${lang === swift ? "nil" : "null"}`);
    } else if (node.type === "as_operator" && node.compact === "as!") {
      report.violation(9, node, "as! stops the program when the type is different");
    } else if (node.type === "type_cast_expression") {
      report.review(9, node, `${short(node, 40)}: throws when the type is different, confirm it is caught`);
    }
  }
}

/** Declarations that postpone a null check to run time, and pointers. */
function checkDeclarations(file, report) {
  for (const node of walk(file.root)) {
    if (file.lang === swift && node.type === "type_annotation" && node.kids.some((k) => k.type === "!")) {
      if (!tokens(node.parent.kid("modifiers")).includes("IBOutlet")) {
        report.review(9, node, `${node.parent.part("name")?.compact ?? "value"} is implicitly unwrapped: stops the program when nil`);
      }
    } else if (file.lang === swift && node.type === "type_identifier" && /^(Unsafe\w*Pointer|OpaquePointer)$/.test(node.text)) {
      report.review(9, node, `${node.text}: raw memory, no checks`);
    } else if (file.lang === dart && node.type === "late") {
      const next = node.parent.kids[node.parent.kids.indexOf(node) + 1];
      report.review(9, node, `late ${next ? short(next, 20) : ""}: fails at run time when read too early`);
    } else if (file.lang === dart && node.text === "late" && node.kids.length === 0) {
      const list = node.parent.kids.slice(node.parent.kids.indexOf(node)).find((k) => /list$|definition$/.test(k.type));
      if (!list || !/=/.test(list.text)) report.review(9, node, "late without a value: fails at run time when read too early");
    } else if (file.lang === dart && node.type === "type_identifier" && node.text === "dynamic" && !/^type_arguments$/.test(node.parent.type)) {
      report.review(9, node, "dynamic turns off type checks: check it once, then use a real type");
    }
    const depth = indexDepth(node);
    if (depth > MAX_CHAIN && indexDepth(node.parent) === 0) {
      report.review(9, node, `${short(node)}: ${depth} levels deep into untyped data, check each one`);
    }
  }
}

/** Number of text keys in a["x"]["y"]["z"]. */
function indexDepth(node) {
  if (!node || !/^(call_expression|postfix_expression|unconditional_assignable_selector|conditional_assignable_selector|null_assertion_expression)$/.test(node.type)) return 0;
  return (node.compact.match(/\[(["'])[^"'\]]*\1\]/g) ?? []).length === 0 || /[(){}]/.test(node.compact.replace(/(["'])[^"']*\1/g, "")) ? 0
    : node.compact.match(/\[(["'])[^"'\]]*\1\]/g).length;
}

function checkSilencers(file, report) {
  for (const c of file.comments) {
    const m = (file.lang === swift ? /swiftlint:disable[\w:]*|periphery:ignore/ : /\bignore(_for_file)?:\s*\w+/).exec(c.text);
    if (m) report.add(10, "VIOLATION", file, c.row, `'${m[0].trim()}' silences a warning: fix the cause instead`);
  }
  if (file.lang !== swift) return;
  file.source.split("\n").forEach((line, i) => {
    const m = /^(?!\s*(?:\/\/|\*)).*?(nonisolated\(unsafe\)|@unchecked\s+Sendable|@preconcurrency)/.exec(line);
    if (m) report.add(10, "VIOLATION", file, i + 1, `'${m[1]}' silences the data-race checks: fix the cause instead`);
  });
}

// ---------------------------------------------------------------- main

function collectPaths(args) {
  const paths = new Set(), skipped = new Set();
  let generated = 0;
  const visit = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => (a.name < b.name ? -1 : 1))) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (SKIP_DIRS.has(entry.name)) skipped.add(entry.name);
        else visit(full);
      } else if (/\.(swift|dart)$/.test(entry.name)) {
        if (GENERATED.test(entry.name)) generated += 1;
        else paths.add(full);
      }
    }
  };
  for (const arg of args) {
    if (!fs.existsSync(arg)) return { error: `no such file or directory: ${arg}` };
    if (fs.statSync(arg).isDirectory()) visit(arg);
    else if (/\.(swift|dart)$/.test(arg)) paths.add(arg);
    else return { error: `not a .swift or .dart file: ${arg}` };
  }
  return { paths: [...paths], skipped, generated };
}

async function main(args) {
  if (args.length === 0 || args[0] === "-h" || args[0] === "--help") {
    const source = fs.readFileSync(fileURLToPath(import.meta.url), "utf8");
    console.log(source.slice(source.indexOf("/*") + 3, source.indexOf("*/")).trim());
    return args.length === 0 ? 2 : 0;
  }
  const { paths, skipped, generated, error } = collectPaths(args);
  if (error || paths.length === 0) {
    console.error(`p10sd: ${error ?? "no .swift or .dart files found"}`);
    return 2;
  }
  await Parser.init();
  const report = new Report();
  const total = { files: 0, units: 0, asserts: 0, branches: 0, unread: 0 };
  for (const lang of [swift, dart]) {
    const mine = paths.filter((p) => path.extname(p) === lang.extension);
    if (mine.length === 0) continue;
    const language = await Language.load(path.join(HERE, "vendor/tree-sitter", lang.grammar));
    checkProject(new Project(mine.map((p) => new SourceFile(p, lang, language))), report, total);
  }
  if (generated > 0) report.notes.push(`${generated} generated file(s) skipped`);
  if (skipped.size > 0) report.notes.push(`skipped folders: ${[...skipped].join(", ")}`);
  return summary(report, total);
}

function checkProject(project, report, total) {
  const units = project.files.flatMap((f) => [...f.units.values()]);
  for (const unit of [...units, ...project.files.map((f) => f.top)]) {
    checkJumps(unit, report);
    checkLoops(project, unit, report);
    checkWaits(project, unit, report);
    checkMemory(unit, report);
    checkLength(unit, report);
    total.asserts += checkAssertions(unit, report);
    checkErrors(unit, report);
    checkDroppedWork(project, unit, report);
    checkHttpStatus(unit, report);
    checkParams(unit, report);
    checkIndirection(unit, report);
  }
  checkRecursion(project, units, report);
  for (const file of project.files) {
    checkSharedState(file, report);
    checkDeclarations(file, report);
    checkSilencers(file, report);
    total.branches += checkDynamic(file, report);
    if (file.unread.length > 0) {
      total.unread += 1;
      const rows = [...new Set(file.unread.sort((a, b) => a[0] - b[0]).map(([a, b]) => (a === b ? `${a}` : `${a}-${b}`)))];
      report.notes.push(`${file.name}: read only in part, syntax not understood at line ${rows.slice(0, 5).join(", ")}${rows.length > 5 ? ", ..." : ""}`);
    }
  }
  total.files += project.files.length;
  total.units += units.filter((u) => u.kind === "function").length;
}

function summary(report, { files, units, asserts, branches, unread }) {
  const density = units ? asserts / units : 0;
  const items = [...report.items.values()].sort((a, b) => (a.file < b.file ? -1 : a.file > b.file ? 1
    : a.row - b.row || a.rule - b.rule || (a.message < b.message ? -1 : 1)));
  const totals = new Map();
  const bump = (rule, level) => { totals.set(`${rule} ${level}`, (totals.get(`${rule} ${level}`) ?? 0) + 1); };
  items.forEach((i) => bump(i.rule, i.level));
  if (units && density < MIN_ASSERTS) bump(5, "VIOLATION");
  if (branches > MAX_CONDITIONALS) bump(8, "VIOLATION");

  const out = items.map((i) => `${i.file}:${i.row}: R${i.rule} ${i.level}  ${i.message}`);
  out.push("", `Files ${files}, functions ${units}, assertions and guards ${asserts}`);
  const verdict = (ok) => (ok ? "ok" : "VIOLATION");
  if (units) out.push(`R5 assertion density ${density.toFixed(2)} per function (minimum ${MIN_ASSERTS.toFixed(1)}): ${verdict(density >= MIN_ASSERTS)}`);
  out.push(`R8 conditional compilation and platform branches ${branches} (maximum ${MAX_CONDITIONALS}): ${verdict(branches <= MAX_CONDITIONALS)}`);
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
  out.push("Not checked here: R10 compiler and linter warnings, types, values that arrive at run time.");
  if (report.unresolved) out.push(`NOTE ${report.unresolved} call(s) through a value: absence of recursion is not shown (Rule 1)`);
  if (report.overloaded) out.push(`NOTE ${report.overloaded} call(s) to overloaded names not followed (Rule 1)`);
  report.notes.forEach((n) => out.push(`NOTE ${n}`));
  console.log(out.join("\n"));
  if (unread) return 2;
  return violations > 0 ? 1 : 0;
}

process.exitCode = await main(process.argv.slice(2));
