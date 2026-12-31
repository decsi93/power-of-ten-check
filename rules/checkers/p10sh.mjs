#!/usr/bin/env node
/*
Check POSIX shell scripts against the adaptation of Holzmann's Power of Ten.

Usage:  node p10sh.mjs PATH [PATH ...]      (files, or directories to search)

The rules were written for C. references/shell.md says what each one means here.
In a directory, files count as shell scripts when they end in .sh or start with a
"#!" line that names sh, dash, ash, ksh or bash. zsh is another language and is not read.
Shell code inside eval, trap, "sh -c", ssh and here-documents is read too, and so are the
risky parts of awk programs.

Each finding is one line:  file:line: R<rule> VIOLATION|REVIEW  message
  VIOLATION  the code breaks the adapted rule
  REVIEW     the tool cannot decide; a person or Claude must read the code

Exit code: 0 no violations, 1 violations found, 2 bad usage or code not fully read.

This reads the syntax tree and never runs the script. An empty report is not proof of
compliance. Rule 10 (zero warnings) needs ShellCheck; only code that is not POSIX and
comments that silence ShellCheck are reported here.

Node 18+. The parser (tree-sitter) and the grammar are in vendor/tree-sitter.
*/

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Language, Parser } from "./vendor/tree-sitter/web-tree-sitter.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MAX_LINES = 60;        // Rule 4
const MIN_ASSERTS = 2.0;     // Rule 5, average per function
const MAX_CONDITIONALS = 2;  // Rule 8, branches on the operating system

const SKIP_DIRS = new Set([".git", "node_modules", "vendor", "dist", "build"]);
const SHEBANG = /^#!.*\b(sh|dash|ash|ksh|mksh|bash)\b/;
const STOP_NAME = /^_?(die|fatal|fail|abort|usage|panic|bail|error_exit|err_exit)$/;
const ENDS_SCRIPT_BY_DESIGN = /^_?(main|die|fatal|fail|abort|usage|help|version|panic|bail|cleanup|on_exit|error_exit|err_exit|\w*(usage|help|version))$/i;
const CHECK_CALL = /^_?(assert\w*|check|require\w*|ensure\w*|need\w*|verify)$/;
const PREFIXES = new Set(["sudo", "doas", "command", "exec", "env", "nohup", "nice", "time", "builtin"]);
// Losing the exit status of these at the start of a pipeline does little harm.
const HARMLESS = new Set(["printf", "echo", ":", "true", "sort", "uniq", "tr", "cut", "head", "tail", "wc", "sed", "awk",
  "grep", "cat", "tee", "fold", "fmt", "basename", "dirname", "date", "seq", "test", "[", "expr", "yes", "set", "env", "id", "uname", "read"]);
const ENVIRONMENT = /\buname\b|\bOSTYPE\b|\$\{?(OS|os|_?os_?(name|type|id)|platform|PLATFORM)\b/;
const SHELL = /^(?:\/\S*\/)?(sh|dash|ash|ksh|mksh|bash|zsh)$/;
const BLOCKS = new Set(["program", "compound_statement", "subshell", "do_group", "if_statement", "elif_clause", "else_clause",
  "case_item", "command_substitution", "while_statement"]);

// ---------------------------------------------------------------- tree

/** Plain copy of a parser node. Comments are kept apart. */
class Node {
  constructor(raw, file, parent, field) {
    Object.assign(this, { file, parent, field, type: raw.type, missing: raw.isMissing, kids: [] });
    this.row = raw.startPosition.row + file.firstRow;
    this.endRow = raw.endPosition.row + file.firstRow;
    this.start = raw.startIndex;
    this.end = raw.endIndex;
  }

  get text() { return this.file.source.slice(this.start, this.end); }

  part(field) { return this.kids.find((k) => k.field === field) ?? null; }

  parts(field) { return this.kids.filter((k) => k.field === field); }

  /** True if this node sits below one of the given types, up to and not including `limit`. */
  under(limit, ...types) {
    for (let n = this.parent; n && n !== limit; n = n.parent) if (types.includes(n.type)) return n;
    return null;
  }
}

function copyTree(raw, file) {
  const root = new Node(raw, file, null, null);
  const todo = [[raw, root]];
  while (todo.length > 0) {
    const [from, to] = todo.pop();
    from.children.forEach((child, i) => {
      if (child.type === "comment") {
        file.comments.push({ text: child.text, row: child.startPosition.row + file.firstRow });
        return;
      }
      const copy = new Node(child, file, to, from.fieldNameForChild(i));
      to.kids.push(copy);
      todo.push([child, copy]);
    });
  }
  return root;
}

/**
 * The grammar joins "A=1 B=2" with the command on the next line, as if both were set only for
 * that command. Take them apart, so that the command gets its own line number back.
 */
function splitAssignments(root) {
  for (const node of [...walk(root)]) {
    if (node.type === "variable_assignments") {
      node.kids.forEach((k) => { k.parent = node.parent; });
      node.parent.kids.splice(node.parent.kids.indexOf(node), 1, ...node.kids);
    }
    const name = node.type === "command" ? node.kids.findIndex((k) => k.field === "name") : -1;
    let at = name;
    const gap = (i) => node.file.source.slice(node.kids[i - 1].end, node.kids[i].start).replace(/\\\n/g, "");
    while (at > 0 && !gap(at).includes("\n")) at -= 1;
    if (at < 1) continue;
    const { start } = node;
    const moved = node.kids.splice(0, at);
    let top = node;
    for (;;) {
      Object.assign(top, { row: node.kids[0].row, start: node.kids[0].start });
      if (BLOCKS.has(top.parent.type) || top.parent.start !== start) break;
      top = top.parent;
    }
    moved.forEach((k) => { k.parent = top.parent; });
    top.parent.kids.splice(top.parent.kids.indexOf(top), 0, ...moved);
  }
}

function* walk(root, stop = () => false) {
  const todo = [...root.kids].reverse();
  while (todo.length > 0) {
    const node = todo.pop();
    yield node;
    if (!stop(node)) for (let i = node.kids.length - 1; i >= 0; i -= 1) todo.push(node.kids[i]);
  }
}

const isFunction = (node) => node.type === "function_definition";
const isLoop = (node) => /^(while|for|c_style_for)_statement$/.test(node.type);
const isKeyword = (node) => /^[^\w$"']*$|^(then|do|done|fi|in|esac|if|while|until|for|case|else|elif)$/.test(node.type);
const short = (node, max = 50) => node.text.replace(/\s+/g, " ").slice(0, max);

/** Name and arguments of a simple command, looking through sudo, env and the like. */
function commandOf(node) {
  if (node?.type === "redirected_statement") return commandOf(node.part("body"));
  if (node?.type === "negated_command") return commandOf(node.kids.at(-1));
  if (node?.type === "test_command") return { node, name: "[", args: [], first: null };
  if (node?.type === "declaration_command") return { node, name: node.kids[0].type, args: node.kids.slice(1), first: null };
  if (node?.type !== "command") return null;
  const first = node.part("name");
  if (!first) return null;
  let words = [first, ...node.kids.filter((k) => k.field === "argument")];
  const direct = !PREFIXES.has(first.text);      // "command f" and "sudo f" never run a function
  // "command -v x" only looks x up.
  while (words.length > 1 && PREFIXES.has(words[0].text) && !/^-\w*[vV]/.test(words[0].text === "command" ? words[1].text : "")) {
    const takesValue = { sudo: /^-[ugpCDRTU]$/, doas: /^-[uC]$/, nice: /^-n$/, env: /^-[uCS]$/, exec: /^-a$/ }[words[0].text];
    words = words.slice(1);
    while (words.length > 1 && /^(-\w+|--[\w=-]+|\w+=.*)$/.test(words[0].text)) words = words.slice(takesValue?.test(words[0].text) && words.length > 2 ? 2 : 1);
  }
  return { node, name: words[0].text, first, args: words.slice(1), called: words[0], direct };
}

// ---------------------------------------------------------------- parsing

/** Short forms that the grammar cannot read, written out. Line numbers stay the same. */
const writtenOut = (text) => text.replace(/\r\n/g, "\n")
  .replace(/^([ \t]*(?:.*[;&|({]\s*|.*(?:\b(?:do|then|else)|\))\s+)?)for[ \t]+(\w+)[ \t]+do\b/gm, '$1for $2 in "$@"; do')
  .replace(/^([ \t]*for[ \t]+\w+)(?=[ \t]*\n[ \t]*do\b)/gm, '$1 in "$@"')
  .replace(/\besac[ \t]+done\b/g, "esac; done")
  .replace(/(<<-?[ \t]*[\w'"]+)((?:[ \t]+(?:-|"[^"\n]*"|\$\w+|\d?>&?[ \t]*[\w/&]+))+)([ \t]*\|)/g, "$2 $1$3");

// Words with | between them at the start of a line, up to the ")". A command in ( ) has blanks between its words.
const CASE_WORD = /(?:\\.|\\\n(?=\S)|"[^"\n]*"|'[^'\n]*'|[^\s()|&;<>"'\\#])+/.source;
const CASE_PATTERN = new RegExp(`^([ \\t]*\\(?[ \\t]*)(?!\\*\\)|"\\*\\))(${CASE_WORD}(?:(?:[ \\t]|\\\\\\n)*\\|(?:[ \\t]|\\\\\\n)*${CASE_WORD})*)(?=[ \\t]*\\)(?:\\s|$))`, "gm");
const same = (sign) => (m, before, part) => before + part.replace(/[^\n]/g, sign);

/**
 * More valid shell that the grammar cannot read, replaced by something of the same length that it
 * can. Used only on files it fails on, and only for the parser: messages show the original.
 */
const REWRITES = [
  (t) => t.replace(/(^|[\s\d}])<>(?=\s*["'$\w/&])/gm, "$1< "),                          // open for reading and writing
  (t) => t.replace(/()\b(0x|\d+#)(?=\$)/g, same(" ")),                                 // $((0x$digits)) and $((10#$digits))
  (t) => t.replace(/(?<=\w)::(?=\w)/g, "__"),                                          // A=1 name::with::colons
  (t) => t.replace(/(\$\(\([^\n]*?\$\{\w+\})(\$\w+)/g, same(" ")),                     // $((${prefix}$1))
  (t) => t.replace(/(\$\{\w+(?:%%?|##?))((?:\\.|"[^"\n]*"|[^}"\\\n])*)(?=\})/g, (m, a, b) => a + b.replace(/\\.|[[\]]|(?<!\$)\{/g, (c) => "_".repeat(c.length))), // ${x%%\]*}
  (t) => t.replace(/(=(?:\$\([^\n]*\)|"[^"\n]*"))([ \t]+2>[ \t]*\/dev\/null)(?=[ \t]*(?:[|&;\n]|$))/g, same(" ")), // x=$(cmd) 2>/dev/null
  (t) => t.replace(/(\$\{\w+(?:\[[^\]\n]*\])?:)((?![-+=?])(?:\$\{[^}\n]*\}|[^{}\n])*)(?=\})/g,           // ${x:$from:$count}
    (m, a, b) => a + b.replace(/[^\w:]/g, "_")),
  (t) => t.replace(/(\$\{\w+(?:\[[^\]\n]*\])?\/\/?)((?:\\.|"[^"\n]*"|'[^'\n]*'|[^}\\"'\n])*)(?=\})/g,        // ${x//&/\&amp;}
    (m, a, b) => a + b.replace(/\\.|"[^"\n]*"|'[^'\n]*'|[^\w/$\s]/g, (c) => "_".repeat(c.length))),
  (t) => t.replace(/(\$\{\w+:?[-+])((?:\\.|[^{}\\"\n]|\$\{\w+\})*)(?=\})/g, (m, a, b) => a + b.replace(/\\.|[();&|<>%]/g, (c) => "_".repeat(c.length))), // ${x:+ ($x)}
  (t) => t.replace(/<<<(?=\s*["$\w])/g, "<  "),                                         // cmd > file <<< "$x"
  (t) => t.replace(/^([ \t]*function[ \t]+[\w-]+)\n([ \t]*)\{/gm, "$1{\n$2 "),           // function name, { on the next line
  (t) => t.replace(/@(?=\w+@)|(?<=@\w+)@/g, "_"),                                      // @NAME@ in a template
  (t) => t.replace(/()(\[[^\]\s]*\\[()][^\]\s]*\])/g, same("_")),                        // [\(\)] in case
  (t) => t.replace(/()(`#[^`\n]*`)/g, same(" ")),                                     // word `# comment` \
  (t) => t.replace(/\}[ \t](?=[ \t]*(?:(?:do|then|done|fi|esac)\b|\}))/g, "};").replace(/\besac[ \t](?=[ \t]*\})/g, "esac;"),
  (t) => t.replace(/(?<=\[ [^\]\n]*)\\[()]/g, "  "),                                     // [ \( a -o b \) -a c ]                           // while { a; } do
  // Patterns in case, such as *"a"*"b"*) and *${x}*) and [0-9]"a")
  (t) => t.replace(/^([ \t]*|.*\bin[ \t]+)\*(?="$)/gm, "$1_").replace(/\*(?=(["'])\n\1)/g, "_").replace(/^.*(?:\)|\\$)/gm, (m) => m.replace(/\*(?=["'])|(?<=["'])\*/g, "_")),
  (t) => t.replace(/^.*(?:\)|\\$)/gm, (m) => m.replace(/(?<=[(|]\s*)\*(?=\$\{?\w)|(?<=\}|\$\w+)\*(?=\))/g, "_")),
  (t) => t.replace(CASE_PATTERN, (m, before, part) => (!/["'*?[]/.test(part) || (/\(/.test(before) && !/[*?[]/.test(part)) ? m
    : before + part.replace(/.\\\n[ \t]*|[^\n]/g, (c) => (c.length > 1 ? `|${c.slice(1)}` : "_")))),
  (t) => t.replace(/()((?:\[[^\]\s"'$]*\])+)(?=["'])/g, same("_")).replace(/(["'])((?:\[[^\]\s"'$]*\])+)/g, same("_")),
  (t) => t.replace(/(\()(\*\\[[\]])(?=\))/g, same("_")),                               // (*\])
  (t) => t.replace(/<<-?[ \t]*(["']?)(\w+)\1[^\n]*\n[\s\S]*?\n[ \t]*\2(?=\n|$)/g, (m) => m.replace(/(?<=\n[^\n]*)(?:(?<!\$)\(|[')])(?=[^\n]*\n)/g, "_")), // ' ( ) in a here-document
  (t) => t.replace(/(<<-?[ \t]*\S+[^\n]*?)(&&|\|\|)(?=[ \t]*\n)/g, same(" ")),              // cat <<EOF && ...
  (t) => t.replace(/<<-?[ \t]*(["'\\]?)(\w+)[^\n]*\n[\s\S]*?\n[ \t]*\2(?=\n|$)/g,                 // EOF2 inside <<EOF
    (m, q, end) => m.replace(/(?<=\n[^\n]*)\b\w+/g, (word) => (word !== end && word.startsWith(end) ? `_${word.slice(1)}` : word))),
  (t) => t.replace(/(\$\{)(\.)(?=sh\.\w+)/g, same("_")).replace(/(\$\{_sh)(\.)(?=\w+\})/g, same("_")),  // ${.sh.version} of ksh93
  (t) => t.replace(/(\s!?==?\s+)(-+)(?=\s+\])/g, same("_")),                           // [ "$x" = - ]
  (t) => t.replace(/(\[\[[^\n]*?\s!?==?\s+)([^\s"'$]*\*[^\s"']*)(?=\s)/g, same("_")),       // [[ $x = a-* && ... ]]
  (t) => t.replace(/(\$\{\w+\[)([^\]\n"]*\$[^\]\n"]*)(?=\])/g, same("_")),                // ${map[$a:$b]}
  (t) => t.replace(/^.*\bfor \(\(.*$/gm, (m) => m.replace(/\[\w+\]/g, (c) => "_".repeat(c.length))),  // for ((i = 0; i < a[0]; ...
  // The grammar takes a function called unsetenv for the command unset.
  (t) => [...t.matchAll(/^[ \t]*((?:unset|export|readonly|local|declare|typeset)\w+)[ \t]*\(\)/gm)]
    .reduce((out, [, name]) => out.replace(new RegExp(`\\b${name}\\b`, "g"), `_${name.slice(1)}`), t),
];

function parse(text, language) {
  const parser = new Parser();
  parser.setLanguage(language);
  const tree = parser.parse(text);
  parser.delete();
  let gaps = 0;            // characters in the parts that were not read, and 1 for each missing sign
  const todo = tree.rootNode.hasError ? [tree.rootNode] : [];
  while (todo.length > 0) {
    const node = todo.pop();
    if (node.isError) gaps += node.endIndex - node.startIndex;
    else if (node.isMissing) gaps += 1;
    else if (node.hasError) todo.push(...node.children);
  }
  return { tree, gaps };
}

/** Try each rewrite, then all together, and keep what closes gaps. */
function closeGaps(text, language) {
  let best = { text, ...parse(text, language) };
  const attempts = [...REWRITES, (t) => REWRITES.reduce((out, rewrite) => rewrite(out), t), ...REWRITES];
  for (const rewrite of attempts) {
    const changed = best.gaps > 0 ? rewrite(best.text) : best.text;
    if (changed === best.text) continue;
    const next = { text: changed, ...parse(changed, language) };
    const [keep, drop] = next.gaps < best.gaps ? [next, best] : [best, next];
    drop.tree.delete();
    best = keep;
  }
  return best;
}

/**
 * Read the text. One construct that the grammar does not know can spoil the reading of a whole
 * file, so repair function by function first, and take over only functions that then have no gap.
 */
function parseBest(text, language) {
  const first = parse(text, language);
  if (first.gaps === 0) return { text, ...first };
  first.tree.delete();
  const repaired = text.replace(/^[\w-]+[ \t]*\(\)[^\n]*\n(?:(?![})]).*\n)*[})].*$/gm, (part) => {
    const best = closeGaps(part, language);
    best.tree.delete();
    return best.gaps === 0 ? best.text : part;
  });
  return closeGaps(repaired, language);
}

// ---------------------------------------------------------------- files and functions

class Unit {
  /** A function, or the code outside all functions (node is the program). */
  constructor(file, node) {
    this.file = file;
    this.node = node;
    this.isTop = !isFunction(node);
    this.name = this.isTop ? "<top level>" : node.part("name").text;
    this.body = this.isTop ? node : node.part("body");
    this.row = this.isTop ? 1 : node.row;
    this.nodes = [...walk(this.body, isFunction)].filter((n) => !isFunction(n));
    this.commands = this.nodes.filter((n) => /^(command|test_command|declaration_command)$/.test(n.type)).map(commandOf).filter(Boolean);
  }

  get ownScope() { return this.body.type === "subshell"; }
}

class SourceFile {
  /**
   * A script, or shell code that stands as text inside one. For the latter `inside` says where:
   * { kind, row, unit, shell }, with shell null when the same shell runs it (eval, trap).
   */
  constructor(name, text, language, inside = null) {
    Object.assign(this, { name, inside, comments: [], zshInside: [], firstRow: inside?.row ?? 1 });
    const host = inside && inside.shell === null ? inside.unit.file : null;
    this.host = host;
    this.source = writtenOut(text);
    // Polyglot: "#!/bin/sh", then exec wish "$0". What follows is not shell.
    const handover = /^[^\n#]*\bexec[ \t]+(?!\S*sh\b(?<!wish|tclsh)[ \t])([\w./-]+)[ \t]+(?:-\S+[ \t]+)*"?\$\{?(?:0|argv0)\}?"?[ \t][^\n]*$/m.exec(this.source);
    if (handover && !this.inside) {
      this.handover = { to: handover[1], row: this.source.slice(0, handover.index).split("\n").length };
      this.source = this.source.slice(0, handover.index + handover[0].length) + "\n";
    }
    this.shebang = /^#!.*/.exec(this.source)?.[0] ?? "";
    this.shell = host?.shell ?? inside?.shell ?? /\b(sh|dash|ash|ksh|mksh|bash|zsh)\b/.exec(this.shebang)?.[1] ?? "";
    const { tree } = parseBest(this.source, language);
    this.root = copyTree(tree.rootNode, this);
    tree.delete();
    splitAssignments(this.root);
    this.unread = [this.root, ...walk(this.root)].filter((n) => n.type === "ERROR" || n.missing).map((n) => n.row);
    const own = new Map();
    for (const node of walk(this.root)) if (isFunction(node)) own.set(node.part("name").text, new Unit(this, node));
    this.top = new Unit(this, this.root);
    this.units = [...own.values()];
    this.functions = new Map([...(host?.functions ?? []), ...own]);
    const all = [this.top, ...this.units].flatMap((u) => u.commands);
    this.names = new Set([...(host?.names ?? []), ...all.map((c) => c.name)]);
    this.options = all.filter((c) => c.name === "set").map((c) => c.args.map((a) => a.text).join(" ")).join(" ") + (host?.options ?? "");
    this.exitOnError = /(^|\s)-[a-z]*e|errexit/.test(this.options);
    this.nounset = /(^|\s)-[a-z]*u|nounset/.test(this.options);
    this.pipefail = /pipefail/.test(this.options);
    this.stoppers = new Set([...(host?.stoppers ?? []), ...this.units.filter((u) => this.endsWithExit(u.body)).map((u) => u.name)]);
    this.constants = new Set(host?.constants);
    for (const c of all.filter((d) => d.name === "readonly")) {
      for (const a of c.args) if (a.type === "variable_assignment" && /^["']?\d+["']?$/.test(a.part("value")?.text ?? "")) this.constants.add(a.part("name").text);
    }
  }

  get depth() { return this.inside ? this.inside.unit.file.depth + 1 : 0; }

  /** All units of the script this code belongs to, for questions like "does anything here clean up?". */
  get related() { return [this.top, ...this.units, ...(this.host?.related ?? [])]; }

  endsWithExit(body) {
    const last = body.kids.filter((k) => !isKeyword(k)).at(-1);
    return commandOf(last)?.name === "exit";
  }

  hasComment(from, to) {
    return this.comments.some((c) => c.row >= from && c.row <= to) || (this.inside?.unit.file.hasComment(from, to) ?? false);
  }

  get codeRows() {
    if (!this.rows) {
      this.rows = new Set();
      for (const n of walk(this.root, (k) => k.type === "heredoc_body")) {
        if (n.type !== "heredoc_body" && (n.kids.length === 0 || /string$/.test(n.type))) {
          for (let r = n.row; r <= n.endRow; r += 1) this.rows.add(r);
        }
      }
    }
    return this.rows;
  }
}

// ---------------------------------------------------------------- report

class Report {
  items = new Map();
  notes = [];
  otherCode = [];
  collectionLoops = 0;
  unresolved = 0;

  add(rule, level, file, row, message) {
    const text = file.inside ? `${message.replaceAll(HOLE, "...")} (inside ${file.inside.kind})` : message;
    this.items.set(`${file.name}\0${row}\0${rule}\0${level}\0${text}`, { file: file.name, row, rule, level, message: text });
  }

  violation(rule, node, message) { this.add(rule, "VIOLATION", node.file, node.row, message); }

  review(rule, node, message) { this.add(rule, "REVIEW", node.file, node.row, message); }

  unlessExplained(rule, node, message) {
    this[node.file.hasComment(node.row - 1, node.endRow) ? "review" : "violation"](rule, node, message);
  }
}

// ---------------------------------------------------------------- what a command does

/** True if the command ends the function or script with an error. */
function stops(file, node) {
  if (!node) return false;
  if (/^(compound_statement|do_group)$/.test(node.type)) {
    return stops(file, node.kids.filter((k) => !isKeyword(k)).at(-1));
  }
  if (node.type === "list") return stops(file, node.kids.at(-1));
  const command = commandOf(node);
  if (!command) return false;
  if (command.name === "return" || command.name === "exit") return command.args[0]?.text !== "0";
  return file.stoppers.has(command.name) || (STOP_NAME.test(command.name) && !file.functions.has(command.name));
}

/** True if the exit status of this node decides what happens next, so that set -e does not act on it. */
function isTested(node, limit) {
  for (let n = node; n && n !== limit; n = n.parent) {
    if (n.field === "condition" || n.type === "negated_command") return true;
    if (n.parent?.type === "elif_clause" && n.parent.kids.indexOf(n) < n.parent.kids.findIndex((k) => k.type === "then")) return true;
    if (n.parent?.type === "list" && n.parent.kids.at(-1) !== n) return true;
    if (/^(subshell|command_substitution|do_group)$/.test(n.type)) return false;
  }
  return false;
}

const isTest = (command) => command && /^(\[|\[\[|test)$/.test(command.name);

/** The test commands in a condition, through &&, || and !. */
function testsIn(node) {
  if (!node) return [];
  if (node.type === "list") return node.kids.flatMap(testsIn);
  if (node.type === "negated_command") return testsIn(node.kids.at(-1));
  const command = commandOf(node);
  return isTest(command) || (command?.name === "command" || /^command\s+-v/.test(node.text)) ? [node] : [];
}

// ---------------------------------------------------------------- rule 1

function resolve(project, unit, name) {
  if (unit.file.functions.has(name)) return unit.file.functions.get(name);
  if (!unit.file.names.has(".") && !unit.file.names.has("source")) return null;
  const found = project.functions.get(name) ?? [];
  return found.length === 1 ? found[0] : null;
}

/** Report every cycle in the call graph (strongly connected components, iterative). */
function checkRecursion(project, files, report) {
  const units = files.flatMap((f) => f.units);
  const graph = new Map(units.map((u) => [u, new Set()]));
  for (const unit of files.flatMap((f) => [f.top, ...f.units])) {
    // What eval runs is called by the function that holds the eval.
    let caller = unit;
    while (caller.isTop && caller.file.inside?.kind === "eval") caller = caller.file.inside.unit;
    for (const c of unit.commands) {
      const target = c.direct && graph.has(caller) ? resolve(project, unit, c.name) : null;
      if (target && graph.has(target) && !target.name.includes(HOLE)) graph.get(caller).add(target);
    }
  }
  const index = new Map(), low = new Map(), onStack = new Set(), stack = [];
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
      if (group.length > 1 || graph.get(unit).has(unit)) {
        const kind = group.length > 1 ? "indirect recursion between" : "direct recursion in";
        report.violation(1, group[0].node, `${kind} ${group.map((u) => u.name).join(", ")}`);
      }
    }
  }
}

function checkJumps(unit, report) {
  for (const { node, name, args, called } of unit.commands) {
    if (/^(break|continue)$/.test(name) && Number(args[0]?.text) > 1) {
      report.violation(1, node, `${name} ${args[0].text} leaves several loops at once: works as a goto`);
    } else if (called && /^["']?\$\{?0\}?["']?$/.test(name)) {
      report.review(1, node, "the script runs itself: confirm that this ends");
    }
    if (name !== "exit" && !unit.file.stoppers.has(name)) continue;
    const piped = node.under(unit.body, "pipeline");
    if (piped && !node.under(piped, "command_substitution", "subshell")) {
      report.review(7, node, `${name} inside a pipeline: most shells end only that part and the script goes on`);
    } else if (name === "exit" && !unit.isTop && !unit.ownScope && !ENDS_SCRIPT_BY_DESIGN.test(unit.name)
        && !node.under(unit.body, "subshell", "command_substitution")) {
      report.review(1, node, `exit in ${unit.name} ends the whole script: return an error instead`);
    }
  }
}

// ---------------------------------------------------------------- rule 2

function leavesLoop(file, body) {
  const todo = body.kids.map((n) => [n, false]);
  while (todo.length > 0) {
    const [node, nested] = todo.pop();
    const command = commandOf(node);
    if (command && (/^(return|exit)$/.test(command.name) || file.stoppers.has(command.name) || (command.name === "break" && !nested))) return true;
    if (command?.name === "break" && Number(command.args[0]?.text) > 1) return true;
    for (const kid of node.kids) if (!isFunction(kid)) todo.push([kid, nested || isLoop(node)]);
  }
  return false;
}

/** Variables that the plain statements of a loop body assign. */
function advanced(body) {
  const names = new Set();
  for (const statement of body.kids) {
    if (statement.type === "variable_assignment") names.add(statement.part("name").text);
    for (const m of statement.type === "command" ? statement.text.matchAll(/\$\(\(\s*(\w+)\s*(?:[-+*]?=)/g) : []) names.add(m[1]);
  }
  return names;
}

const COMPARE = /^(?:\[|test)\s+["']?\$\{?(\w+)\}?["']?\s+-(lt|le|gt|ge|ne)\s+["']?(?:\$\{?(\w+)\}?|(\d+))["']?(?:\s*\])?$/;

function whyUnbounded(file, loop, condition, body) {
  const parts = [];
  const todo = [condition];
  while (todo.length > 0) {
    const n = todo.pop();
    if (n.type === "list" && n.kids[1]?.type === "&&") todo.push(n.kids[2], n.kids[0]);
    else parts.push(n);
  }
  if (parts.some((p) => p.type === "list")) return "condition has ||, so no single bound ends the loop";
  const reads = parts.map(commandOf).find((c) => c?.name === "read");
  if (reads) {
    const fed = loop.parent?.type === "redirected_statement" || loop.under(null, "pipeline") || reads.node.parent?.type === "redirected_statement";
    return fed ? "collection" : "reads input that nobody in this script provides: can wait for ever";
  }
  const isUntil = loop.kids[0].type === "until";
  const skips = [...walk(body)].some((n) => commandOf(n)?.name === "continue");
  let reason = "no comparison with a constant upper bound in the condition";
  for (const part of parts) {
    const m = COMPARE.exec(part.text.replace(/\s+/g, " "));
    if (!m) continue;
    const [, name, op, limitName, limitNumber] = m;
    if (!limitNumber && !file.constants.has(limitName) && !/^[A-Z][A-Z0-9_]*$/.test(limitName)) continue;
    const up = isUntil ? /^g/.test(op) : /^l/.test(op);
    if (!advanced(body).has(name) || skips) reason = `cannot see '${name}' advance on every pass`;
    else if (op === "ne") reason = `-ne misses the limit if '${name}' jumps over it: use -lt`;
    else if (!up) reason = `counts down, so the start value of '${name}' is the bound: confirm it is limited`;
    else return null;
  }
  return reason;
}

function checkLoops(unit, report) {
  const { file } = unit;
  for (const loop of unit.nodes.filter(isLoop)) {
    const body = loop.part("body");
    if (!body) continue;
    if (loop.type === "for_statement") {
      const outputs = loop.parts("value").flatMap((v) => [v, ...walk(v)]).filter((n) => n.type === "command_substitution");
      const counted = outputs.length === 1 && /^[$(`]+\s*seq\s+[\d\s]+[)`]$/.test(outputs[0].text);
      if (outputs.length > 0 && !counted) report.review(2, loop, `loops over the output of ${short(outputs[0], 40)}: confirm it is limited`);
      else if (loop.parts("value").some((v) => /[$*?]/.test(v.text)) || loop.parts("value").length === 0) report.collectionLoops += 1;
      continue;
    }
    const condition = loop.part("condition");
    const first = commandOf(condition);
    const endless = condition && (loop.kids[0].type === "while" ? /^(:|true|\[ 1 \])$/ : /^false$/).test(condition.text.trim());
    if (endless) {
      if (leavesLoop(file, body)) report.violation(2, loop, "endless loop with an exit: no upper bound");
      else report.review(2, loop, "endless loop: allowed only if meant never to end (service)");
      continue;
    }
    const reason = condition ? whyUnbounded(file, loop, condition, body) : "condition not understood";
    if (reason === "collection") report.collectionLoops += 1;
    else if (reason && first && !isTest(first) && first.name !== "read") {
      report.review(2, loop, `repeats until '${short(condition, 40)}' changes: no limit on the number of tries`);
    } else if (reason) report.review(2, loop, `bound not shown: ${reason}`);
  }
}

const hasOption = (args, pattern) => args.some((a) => pattern.test(a.text));

function checkWaits(unit, report) {
  for (const { node, name, args } of unit.commands) {
    const opaque = args.some((a) => /^("?\$[@{]|\$\w)/.test(a.text) && /@|opt|arg|flag/i.test(a.text)) || hasOption(args, /^(-K|--config)/);
    if (name === "curl" && !hasOption(args, /^--max-time|^-[a-zA-Z]*m[\d.]*$/)) {
      report[opaque ? "review" : "violation"](2, node, "curl without --max-time can wait for ever");
    } else if (name === "wget" && !hasOption(args, /^--(read-)?timeout|^-T/)) {
      report.review(2, node, "wget without --timeout and --tries waits up to 15 minutes per try, 20 tries");
    } else if (/^(ssh|scp|sftp)$/.test(name) && !hasOption(args, /ConnectTimeout/)) {
      report.review(2, node, `${name} without -o ConnectTimeout=... has no time limit of its own`);
    } else if (name === "nc" && !hasOption(args, /^-\w*w/)) {
      report.review(2, node, "nc without -w has no time limit");
    } else if (name === "tail" && hasOption(args, /^-\w*[fF]|^--follow/)) {
      report.review(2, node, "tail -f never ends");
    } else if (name === "read" && !node.under(unit.body, "while_statement", "pipeline") && node.parent?.type !== "redirected_statement") {
      report.review(2, node, "read waits for a person or for input from the caller");
    }
  }
}

// ---------------------------------------------------------------- rules 3 to 6

function checkMemory(unit, report) {
  const { file } = unit;
  const cleansUp = file.related.some((u) => u.commands.some((c) => c.name === "trap" && hasOption(c.args, /^(EXIT|0)$/)));
  for (const { node, name } of unit.commands) {
    if (name === "mktemp" && !cleansUp) report.violation(3, node, "mktemp without trap ... EXIT: files stay behind when the script stops");
  }
  for (const node of unit.nodes) {
    if (node.type === "command_substitution" && node.parent?.type !== "for_statement") {
      const inner = node.kids.map(commandOf).find(Boolean);
      if (inner && /^(cat|curl|wget|find)$/.test(inner.name)) {
        report.review(3, node, `keeps the whole output of ${inner.name} in memory: confirm a size limit`);
      }
    } else if (node.type === "variable_assignment" && node.under(unit.body, "do_group")) {
      const name = node.part("name").text;
      const value = node.part("value");
      if (/^\w+$/.test(name) && value && value.type !== "arithmetic_expansion" && [...value.text.matchAll(/\$\{?(\w+)/g)].some((use) => use[1] === name) && !/%|#|\$\(/.test(value.text)) {
        report.review(3, node, `'${name}' grows on every pass: confirm a limit`);
      }
    } else if (node.type === "file_redirect" && /^["']?\/tmp\/[^$]/.test(node.part("destination")?.text ?? "")) {
      report.review(3, node, `fixed name ${short(node.part("destination"), 30)}: another user or run can hold it, use mktemp`);
    } else if (node.type === "&" && !/_expression$|^arithmetic_expansion$|^file_redirect$/.test(node.parent.type)) {
      if (node.under(unit.body, "do_group") && !file.names.has("wait")) report.review(3, node, "starts background jobs in a loop: confirm a limit");
      if (!file.names.has("wait")) report.violation(7, node, "background job without wait: its exit status is lost");
    }
  }
}

function checkLength(unit, report) {
  const { file } = unit;
  let size = 0;
  if (!unit.isTop || file.units.length === 0) {
    for (let r = unit.row; r <= unit.node.endRow; r += 1) size += file.codeRows.has(r) ? 1 : 0;
  }
  const statements = unit.nodes.filter((n) => BLOCKS.has(n.parent?.type) && !isKeyword(n) && n.field !== "condition").length;
  size = Math.max(size, statements);
  if (size > MAX_LINES) {
    report.add(4, "VIOLATION", file, unit.row, `${unit.isTop ? "top-level code" : unit.name} is ${size} lines (limit ${MAX_LINES})`);
  }
}

const isFixedTest = (node) => /^(true|false|:|(\[|test)\s+["']?\w*["']?(\s+(=|-eq|-ne|!=)\s+["']?\w*["']?)?\s*\]?)$/.test(node.text.trim());

/** Return the number of checks that count: tests that stop the function, and ${x:?message}. */
function checkAssertions(unit, report) {
  const { file } = unit;
  let count = 0;
  const check = (test, node) => {
    if (isFixedTest(test)) report.violation(5, node, "check can never change outcome");
    else count += 1;
  };
  for (const node of unit.nodes) {
    if (node.type === "list" && stops(file, node.kids.at(-1))) {
      const tests = testsIn(node.kids[0]);
      if (tests.length > 0) check(tests[0], node);
    } else if (/^(if_statement|elif_clause)$/.test(node.type)) {
      const then = node.kids.findIndex((k) => k.type === "then");
      const end = node.kids.findIndex((k, i) => i > then && /^(elif_clause|else_clause|fi)$/.test(k.type));
      const last = node.kids.slice(then + 1, end < 0 ? undefined : end).filter((k) => !isKeyword(k)).at(-1);
      const tests = node.kids.slice(0, then).flatMap(testsIn);
      if (stops(file, last) && tests.length > 0) check(tests[0], node);
    } else if (node.type === "expansion" && node.kids.some((k) => /^:?\?$/.test(k.type))) {
      count += 1;
    } else if (node.type === "case_item" && /^\(?\*\)/.test(node.text)) {
      const last = node.kids.filter((k) => !isKeyword(k) && k.field !== "value" && k.type !== "termination").at(-1);
      if (stops(file, last)) count += 1;
    }
  }
  return count + unit.commands.filter((c) => CHECK_CALL.test(c.name)).length;
}

/** Variables a unit sets in the scope of the whole script. */
function globalsSet(unit) {
  const names = new Map();
  const local = new Set();
  const inner = (n) => n.under(unit.body, "subshell", "command_substitution", "command", "pipeline");
  for (const c of unit.commands.filter((d) => /^(local|typeset|declare)$/.test(d.name))) {
    for (const a of c.args) local.add((a.part("name") ?? a).text);
  }
  for (const n of unit.nodes) {
    if (n.type === "variable_assignment" && !inner(n) && !/^(local|readonly|export|typeset|declare)$/.test(n.parent.kids[0].type)) {
      names.set(n.part("name")?.text ?? "", n);
    } else if (n.type === "for_statement" && !inner(n)) {
      names.set(n.part("variable").text, n);
    }
  }
  for (const c of unit.commands.filter((d) => d.name === "read" && !inner(d.node))) {
    for (const a of c.args) if (/^[a-zA-Z_]\w*$/.test(a.text)) names.set(a.text, c.node);
  }
  for (const name of [...local, "IFS", "PATH", "OPTIND", "_", ""]) names.delete(name);
  return names;
}

function checkScope(file, report) {
  const setBy = new Map();
  const sets = new Map([file.top, ...file.units].map((u) => [u, u.ownScope ? new Map() : globalsSet(u)]));
  for (const [unit, names] of sets) for (const name of names.keys()) setBy.set(name, [...(setBy.get(name) ?? []), unit]);
  for (const unit of file.units) {
    const only = [], shared = [];
    for (const name of sets.get(unit).keys()) {
      const other = setBy.get(name).find((u) => u !== unit);
      if (other) shared.push(`${name} (also in ${other.name})`);
      else only.push(name);
    }
    const some = (list) => `${list.slice(0, 5).join(", ")}${list.length > 5 ? `, and ${list.length - 5} more` : ""}`;
    if (shared.length > 0) report.add(6, "VIOLATION", file, unit.row, `${unit.name} sets variables that other code sets too: ${some(shared)}`);
    if (only.length > 0) report.add(6, "REVIEW", file, unit.row, `${unit.name} sets variables of the whole script: ${some(only)}`);
  }
  const locals = [file.top, ...file.units].flatMap((u) => u.commands).filter((c) => c.name === "local");
  if (locals.length > 0) {
    report.review(6, locals[0].node, `local used ${locals.length} time(s): not in POSIX, though most shells have it; a ( ) function body is`);
  }
}

// ---------------------------------------------------------------- rule 7

function checkFile(file, report) {
  const runs = file.top.commands.some((c) => !/^(set|\.|source|readonly|export|:|umask|unset)$/.test(c.name));
  // Without a #! line the file is probably read by another script, which may have set the options.
  const [level, note] = file.shebang ? ["VIOLATION", ""] : ["REVIEW", " (fine if the script that reads this file sets it)"];
  if (runs && !file.exitOnError) report.add(7, level, file, file.firstRow, `no set -e: the script goes on after a failed command${note}`);
  if (runs && !file.nounset) report.add(7, level, file, file.firstRow, `no set -u: a misspelt variable is silently empty${note}`);
  if (file.pipefail && !/^(bash|ksh|mksh)$/.test(file.shell)) report.add(7, "REVIEW", file, file.firstRow, "pipefail: in POSIX since 2024, but older shells such as dash 0.5.12 stop with an error");
}

function checkStatus(unit, report) {
  const { file } = unit;
  for (const node of unit.nodes) {
    if (node.type === "list" && node.kids[1]?.type === "||" && /^(true|:)$/.test(node.kids.at(-1).text.trim())) {
      report.unlessExplained(7, node, `'${short(node.kids[0], 30)}' || true: the error is ignored`);
    } else if (node.type === "pipeline" && !file.pipefail) {
      const lost = node.kids.slice(0, -1).map(commandOf).filter((c) => c && !HARMLESS.has(c.name));
      if (lost.length > 0) report.review(7, node, `pipeline hides a failure of ${lost.map((c) => short(c.called ?? c.node, 20)).join(", ")}`);
    } else if (node.type === "redirected_statement" && !isTested(node, unit.body)) {
      const quiet = node.parts("redirect").some((r) => /^(2|&)>+\s*\/dev\/null$/.test(r.text)) || />\s*\/dev\/null\s+2>&1/.test(node.text);
      if (quiet && !file.hasComment(node.row - 1, node.endRow)) report.review(7, node, "error message thrown away: add a comment saying why");
    }
  }
  for (const { node, name, args } of unit.commands) {
    if (/^(export|readonly|local|typeset|declare)$/.test(name)) {
      for (const a of args) {
        const value = a.type === "variable_assignment" ? a.part("value") : null;
        if (value && [value, ...walk(value)].some((n) => n.type === "command_substitution")) {
          report.violation(7, a, `${name} hides the exit status of $(...): assign first, then ${name}`);
        }
      }
    } else if (name === "curl" && !hasOption(args, /^--fail|^-[a-zA-Z]*f[a-zA-Z]*$|http_code|response_code/)) {
      report.violation(7, node, "curl without --fail: HTTP 4xx and 5xx count as success");
    }
  }
}

/** set -e does nothing inside a function that is called in a condition. */
function checkSwitchedOff(file, report) {
  if (!file.exitOnError) return;
  const reported = new Set();
  for (const unit of [file.top, ...file.units]) {
    for (const c of unit.commands) {
      const target = c.direct ? file.functions.get(c.name) : null;
      if (!target || reported.has(target) || !isTested(c.node, unit.body)) continue;
      const loose = target.commands.filter((d) => d.called && !HARMLESS.has(d.name) && !/^(return|exit|shift|trap|local|read|unset)$/.test(d.name)
        && !isTested(d.node, target.body) && !file.stoppers.has(d.name));
      if (loose.length < 2) continue;
      reported.add(target);
      report.review(7, target.node, `${target.name} is called in a condition (line ${c.node.row}), so set -e is off inside it: `
        + `check each command (${loose.slice(0, 3).map((d) => d.name).join(", ")})`);
    }
  }
}

function checkParams(unit, report) {
  const text = unit.isTop && unit.file.units.length > 0 ? unit.nodes.filter((n) => n.type === "command").map((n) => n.text).join("\n") : unit.body.text;
  const used = new Set();
  for (const n of unit.nodes) if (n.type === "simple_expansion" && /^\$[1-9]$/.test(n.text)) used.add(n.text[1]);
  if (used.size === 0 || /\$\{?#\}?(?=["\s\])])/.test(text) || CHECK_CALL.test(unit.name) || unit.file.stoppers.has(unit.name)) return;
  const tested = new Set();
  const names = new Map();
  for (const n of unit.nodes.filter((k) => k.type === "variable_assignment")) {
    const from = /^"?\$\{?([1-9])\b/.exec(n.part("value")?.text ?? "");
    if (from) names.set(n.part("name").text, from[1]);
  }
  for (const n of unit.nodes) {
    const inTest = n.type === "test_command" || isTest(commandOf(n)) || (n.type === "case_statement" && n.part("value"));
    const area = inTest ? (n.type === "case_statement" ? n.part("value").text : n.text) : n.type === "expansion" && /:?\?/.test(n.text) ? n.text : "";
    for (const m of area.matchAll(/\$?\{?(\w+)/g)) tested.add(names.get(m[1]) ?? m[1]);
  }
  const missing = [...used].filter((p) => !tested.has(p)).sort();
  if (missing.length > 0) report.add(7, "REVIEW", unit.file, unit.row, `${unit.name}: argument never tested: ${missing.map((p) => `$${p}`).join(", ")}`);
}

// ---------------------------------------------------------------- rules 8 to 10

/** Return the number of branches on the operating system. */
function checkDynamic(unit, report) {
  let branches = 0;
  for (const { node, name, args } of unit.commands) {
    if (name === "eval") report.violation(8, node, "eval runs text as code");
    else if (name === "alias") report.violation(8, node, "alias changes what a command name means");
    else if (/^(\.|source)$/.test(name) && /\$/.test(args[0]?.text ?? "") && !/^"?\$\{?(0|here|dir|script_?dir|root)/i.test(args[0].text)) {
      report.review(8, node, `runs the file ${short(args[0], 30)}, chosen at run time`);
    } else if (SHELL.test(name)) {
      const pipe = node.under(unit.body, "pipeline");
      const inHeredoc = pipe?.parent.type === "heredoc_redirect";      // then the text is in the script, and is checked
      if (pipe && !inHeredoc && args.every((a) => /^-/.test(a.text)) && pipe.kids[0] !== node) {
        report.violation(8, node, `pipes text into ${name}: runs code that nobody has read`);
      }
    }
  }
  for (const node of unit.nodes) {
    if (!/^(if_statement|elif_clause|case_statement)$/.test(node.type)) continue;
    const end = node.kids.findIndex((k) => /^(then|in)$/.test(k.type));
    if (ENVIRONMENT.test(node.kids.slice(0, end).map((k) => k.text).join(" "))) {
      branches += 1;
      report.review(8, node, "branch on the operating system: justify it in a comment");
    }
  }
  return branches;
}

const SAFE_EXPANSION = /^\$(\{#\w+\}|[#?$!-]|\{[#?$!-]\}|\{?(PPID|LINENO|UID|EUID|OPTIND|RANDOM|SECONDS)\}?)$/;

function checkIndirection(unit, report) {
  for (const { node, called } of unit.commands) {
    if (!called || !/^["']?\$/.test(called.text) || /^["']?\$\{?0\b/.test(called.text)) continue;
    report.unresolved += 1;
    if (/^"\$@"$|^\$@$|^"\$\*"$/.test(called.text)) report.review(9, node, "runs its arguments as a command: confirm who calls it with what");
    else report.violation(9, node, `runs ${short(called, 30)}: command chosen at run time`);
  }
  for (const node of unit.nodes) {
    if (!/^(simple_expansion|expansion|command_substitution)$/.test(node.type) || SAFE_EXPANSION.test(node.text)) continue;
    const parent = node.parent.type === "concatenation" ? node.parent : node;
    const holder = parent.parent;
    if (parent.field === "argument" || /^(binary_expression|unary_expression|test_command)$/.test(holder.type)) {
      if (holder.under(unit.body, "arithmetic_expansion") || /^\[\[/.test(holder.text)) continue;
      report.violation(9, node, `${short(node, 30)} without quotes: split at spaces and expanded as file names`);
    } else if (holder.type === "for_statement" && node.type !== "command_substitution" && !/^\$[@*]$/.test(node.text)) {
      report.review(9, node, `${short(node, 30)} is split into words on purpose? A space or * inside a value breaks it`);
    }
  }
  for (const { node, name, args } of unit.commands) {
    if (name !== "rm" || !hasOption(args, /^-\w*[rR]|^--recursive/)) continue;
    for (const a of args) {
      if (/^"?\$(\w+|\{\w+\})"?\//.test(a.text)) report.violation(9, node, `rm -r ${short(a, 30)}: starts at / when the variable is empty, use \${name:?}`);
    }
  }
}

function checkSilencers(file, report) {
  for (const c of file.comments) {
    const m = /shellcheck\s+disable=[\w,-]+/.exec(c.text);
    if (m) report.add(10, "VIOLATION", file, c.row, `'${m[0]}' silences a warning: fix the cause instead`);
  }
}

// ---------------------------------------------------------------- code that stands as text

const HOLE = "_X_";          // stands for a value that the outer script puts into the text
const isHole = (node) => /^(simple_expansion|expansion|command_substitution|arithmetic_expansion)$/.test(node.type);

/** Values that can bring in anything: not numbers such as $# or $((n)), and not numeric constants. */
function openHoles(file, nodes) {
  return nodes.flatMap((n) => [n, ...walk(n, isHole)]).filter((n) => isHole(n) && n.type !== "arithmetic_expansion"
    && !SAFE_EXPANSION.test(n.text) && !file.constants.has(n.text.replace(/^\$\{?|\}$/g, "")));
}

/** The text that the shell makes of one word or here-document, with a mark for every inserted value. */
function textOf(node, quoted = false) {
  if (isHole(node)) return HOLE + "\\\n".repeat(node.endRow - node.row);
  if (node.type === "concatenation") return node.kids.map((k) => textOf(k)).join("");
  if (node.type === "raw_string") return node.text.slice(1, -1);
  const edge = node.type === "string" ? 1 : 0;
  const escape = edge ? /\\([\\$`"])/g : node.type === "heredoc_body" ? /\\([\\$`])/g : /\\(.)/g;
  const plain = (from, to) => (quoted ? node.file.source.slice(from, to) : node.file.source.slice(from, to).replace(escape, "$1"));
  let out = "", from = node.start + edge;
  for (const kid of quoted ? [] : node.kids.filter(isHole)) {
    out += plain(from, kid.start) + textOf(kid);
    from = kid.end;
  }
  return out + plain(from, node.end - edge);
}

function textOfWords(words) {
  let out = "", row = words[0].row;
  for (const word of words) {
    if (out) out += "\\\n".repeat(word.row - row) || " ";
    out += textOf(word);
    row = word.endRow;
  }
  return out;
}

/** What ssh runs on the other machine: the words after the options and the host. */
function remoteWords(args) {
  let at = 0;
  while (/^-/.test(args[at]?.text ?? "")) at += /^-[bcDEeFIiJLlmOopQRSWw]$/.test(args[at].text) ? 2 : 1;
  return args.slice(at + 1);
}

/** The shell that reads its script from standard input here: its name, "" if unknown, null if none does. */
function shellOnInput(command) {
  const words = command.name === "ssh" ? remoteWords(command.args) : [command.called, ...command.args].filter(Boolean);
  if (command.name === "ssh" && words.length === 0) return "";
  if (/^(cat|echo|printf|grep|tee|command|type|which)$/.test(command.name)) return null;
  const at = words.findLastIndex((w) => SHELL.test(w.text));
  if (at < 0) return null;
  const rest = words.slice(at + 1).map((w) => w.text);
  return rest.every((t) => /^-/.test(t)) || rest.includes("-s") ? SHELL.exec(words[at].text)[1] : null;
}

const readersOf = (heredoc) => [heredoc.parent.part("body") ?? heredoc.parent, ...walk(heredoc, (k) => k.type === "heredoc_body")]
  .filter((n) => n.type === "command").map(commandOf).filter(Boolean);

/** Shell code inside this unit's words and here-documents. */
function* piecesOf(unit) {
  for (const c of unit.commands) {
    const words = [c.called, ...c.args].filter(Boolean);
    if (c.name === "eval" && c.args.length > 0) yield { kind: "eval", words: c.args, shell: null };
    if (c.name === "trap" && c.args.length > 1 && !/^(-.*|\w*|''|"")$/.test(c.args[0].text)) yield { kind: "trap", words: [c.args[0]], shell: null };
    const remote = c.name === "ssh" ? remoteWords(c.args) : [];
    if (remote.length > 0 && !SHELL.test(remote[0].text)) yield { kind: "ssh", words: remote, shell: "" };
    const at = words.findIndex((w) => SHELL.test(w.text));
    const option = at < 0 ? -1 : words.findIndex((w, i) => i > at && /^-\w*c$/.test(w.text) && words.slice(at + 1, i).every((o) => /^-/.test(o.text)));
    if (option > 0 && words[option + 1]) yield { kind: `${words[at].text} -c`, words: [words[option + 1]], shell: SHELL.exec(words[at].text)[1], by: c.name };
  }
  for (const heredoc of unit.nodes.filter((n) => n.type === "heredoc_redirect")) {
    const body = heredoc.kids.find((k) => k.type === "heredoc_body");
    if (!body) continue;
    const written = /^\s*#!.*\b(sh|dash|ash|ksh|mksh|bash)\b/.exec(body.text)?.[1];
    const shell = written ?? readersOf(heredoc).map(shellOnInput).find((r) => r !== null);
    if (shell === undefined) continue;
    const quoted = /['"\\]/.test(heredoc.kids.find((k) => k.type === "heredoc_start")?.text ?? "");
    yield { kind: "here-document", words: [body], shell, quoted, text: textOf(body, quoted).replace(/^\t+/gm, "") };
  }
}

/** The script and all shell code inside it, code within code included (at most 3 levels). */
function withInnerCode(script, language) {
  const files = [script];
  for (const file of files) {
    for (const unit of file.depth < 3 ? [file.top, ...file.units] : []) {
      for (const piece of piecesOf(unit)) {
        if (piece.shell === "zsh") {
          script.zshInside.push(piece.words[0].row);
          continue;
        }
        const text = piece.text ?? textOfWords(piece.words);
        if (!text.replaceAll(HOLE, "").trim()) continue;      // nothing but values: eval itself is reported
        const inner = new SourceFile(file.name, text, language, { ...piece, unit, row: piece.words[0].row });
        inner.holes = piece.quoted ? [] : openHoles(file, piece.words);
        files.push(inner);
      }
    }
  }
  return files;
}

/** Rule 8 for code that stands as text: values must not become part of it. */
function checkText(file, report) {
  const { kind, words, by } = file.inside;
  const some = file.holes.length > 0 ? short(file.holes[0], 30) : "";
  const node = words[0];
  if (some && kind === "trap") {
    report.violation(8, node, `trap text in double quotes: ${some} is put in now and read as code later: use single quotes`);
  } else if (some && / -c$/.test(kind)) {
    report.violation(8, node, `${kind} with ${some} inside the text: pass it as an argument instead`);
  } else if (some && kind === "ssh") {
    report.review(8, node, `ssh sends ${some} as part of a command: a space, quote or ; in the value changes that command`);
  } else if (some && kind === "here-document") {
    report.review(8, node, `here-document with code: ${some} is put into the code, so its value is read as code`);
  }
  if (/^(find|xargs)$/.test(by) && file.source.includes("{}")) {
    report.violation(8, node, `{} inside the text of ${kind}: a file name is read as code: pass it as an argument`);
  }
  if (file.unread.length === 0) return;
  if (some) report.review(8, node, `text for ${kind} cannot be read without the values in it: read it yourself`);
  else report.notes.push(`${file.name}: code inside ${kind} at line ${node.row} read only in part`);
}

// ---------------------------------------------------------------- other languages inside the script

const ONE_LINERS = [
  [/^(python[\d.]*)$/, /^-\w*c$/, "p10py.py"], [/^(node|deno|bun)$/, /^(-e|-p|--eval|--print|eval)$/, "p10js.mjs"],
  [/^(perl|ruby)$/, /^-\w*[eE]$/, null], [/^php$/, /^-r$/, null], [/^osascript$/, /^-e$/, null],
];
const TAKES_VALUE = { awk: [[/^-[Fvf]$/, 1]], jq: [[/^--(arg|argjson|slurpfile|rawfile)$/, 2], [/^(-f|--from-file|--indent|-L)$/, 1]], sed: [[/^-[fl]$/, 1]] };

/** The program argument of awk, jq or sed, or null if it comes from a file. */
function programOf(tool, args) {
  for (let i = 0; i < args.length; i += 1) {
    const { text } = args[i];
    if (tool === "sed" && /^(-\w*e|--expression)$/.test(text)) return args[i + 1] ?? null;
    if (/^(-f|--file|--from-file)/.test(text)) return null;
    const skip = TAKES_VALUE[tool].find(([option]) => option.test(text));
    if (skip) i += skip[1];
    else if (!/^(-|''$|""$)/.test(text)) return args[i];
  }
  return null;
}

/** awk text of the same length, with the contents of strings, patterns and comments blanked out. */
const blankAwk = (text) => text.replace(/"(?:\\.|[^"\\\n])*"|#[^\n]*|(?<=(?:^|[(,~!{;&|\n]|\breturn)\s*)\/(?:\\.|\[[^\]\n]*\]|[^/\\\n])+\//g,
  (m) => (m[0] === '"' ? `"${" ".repeat(m.length - 2)}"` : " ".repeat(m.length)));

/** End of the bracket that opens at `at`. */
function closing(text, at) {
  const [open, close] = text[at] === "(" ? "()" : "{}";
  let depth = 0;
  for (let i = at; i < text.length; i += 1) {
    if (text[i] === open) depth += 1;
    else if (text[i] === close && (depth -= 1) === 0) return i;
  }
  return text.length;
}

/** Rules 1, 2 and 8 in an awk program. Its other rules are not checked. */
function checkAwk(node, text, report) {
  const code = blankAwk(text);
  const at = (index) => ({ file: node.file, row: node.row + text.slice(0, index).split("\n").length - 1 });
  for (const m of code.matchAll(/\bwhile\s*\(/g)) {
    const open = m.index + m[0].length - 1;
    const condition = code.slice(open + 1, closing(code, open)).trim();
    if (/\bgetline\b/.test(condition) && !/>\s*0|>=\s*1|==\s*1/.test(condition)) {
      report.violation(2, at(m.index), "awk: getline returns -1 when a file cannot be read, so this loop never ends: compare with > 0");
    } else if (/^[1-9]\d*$/.test(condition)) report.violation(2, at(m.index), "awk: endless loop, no upper bound");
  }
  for (const m of code.matchAll(/\bfor\s*\([^;()]*;\s*;/g)) report.violation(2, at(m.index), "awk: endless loop, no upper bound");
  const bodies = new Map();
  for (const m of code.matchAll(/\bfunc(?:tion)?\s+(\w+)\s*\([^)]*\)\s*\{/g)) {
    const open = m.index + m[0].length - 1;
    bodies.set(m[1], { index: m.index, calls: [...code.slice(open, closing(code, open)).matchAll(/\b(\w+)\(/g)].map((c) => c[1]) });
  }
  for (const [name, { index, calls }] of bodies) {
    const seen = new Set(calls);
    for (const other of seen) (bodies.get(other)?.calls ?? []).forEach((c) => seen.add(c));
    if (seen.has(name)) report.violation(1, at(index), `awk: ${name} calls itself, directly or through others`);
  }
  const isFixed = (part) => /^\(*\s*"\s*"\s*\)*$/.test(part.trim());
  const commands = [
    ...[...code.matchAll(/\bsystem\s*\(/g)].map((m) => [m.index, code.slice(m.index + m[0].length, closing(code, m.index + m[0].length - 1))]),
    ...[...code.matchAll(/([^;{}()\n|]*)\|&?\s*getline/g)].filter((m) => m[1].trim()).map((m) => [m.index, m[1]]),
    ...[...code.matchAll(/\bprintf?\b[^;}\n|]*\|&?(?!\|)\s*([^;}\n]*)/g)].map((m) => [m.index, m[1]]),
  ];
  for (const [index, part] of commands) {
    if (!isFixed(part)) report.violation(8, at(index), "awk builds a shell command from data: its value is read as code");
  }
}

function checkOtherCode(unit, report) {
  const { file } = unit;
  for (const { node, name, args } of unit.commands) {
    const tool = /^(?:[gmn]?awk|jq|g?sed)$/.test(name) ? name.replace(/^[gmn](?=awk|sed)/, "") : null;
    const program = tool ? programOf(tool, args) : null;
    if (program) {
      const hole = openHoles(file, [program])[0];
      const how = { awk: `awk program with ${hole?.text.slice(0, 30)} inside: the value is read as code: pass it with -v`,
        jq: `jq program with ${hole?.text.slice(0, 30)} inside: the value is read as code: pass it with --arg`,
        sed: `sed command with ${hole?.text.slice(0, 30)} inside: a / & or line break in the value changes the command` }[tool];
      if (hole) report[tool === "sed" ? "review" : "violation"](8, node, how);
      if (tool === "awk") checkAwk(program, textOf(program), report);
    }
    const language = ONE_LINERS.find(([known]) => known.test(name));
    const option = language ? args.findIndex((a) => language[1].test(a.text)) : -1;
    if (option < 0 || !args[option + 1]) continue;
    report.otherCode.push({ node, name, checker: language[2] });
    const hole = openHoles(file, [args[option + 1]])[0];
    if (hole) report.violation(8, node, `${name} code with ${short(hole, 30)} inside: the value is read as code: pass it as an argument`);
  }
  for (const heredoc of unit.nodes.filter((n) => n.type === "heredoc_redirect")) {
    for (const { node, name, args } of readersOf(heredoc)) {
      const language = ONE_LINERS.find(([known]) => known.test(name));
      if (language && args.every((a) => /^-/.test(a.text)) && args[0]?.text !== "-c") report.otherCode.push({ node, name, checker: language[2] });
    }
  }
}

// ---------------------------------------------------------------- portability (rule 10)

const hasKid = (node, types) => node.kids.some((k) => types.test(k.type));
const operatorIn = (node, pattern) => node.kids.some((k) => k.field === "operator" && pattern.test(k.text));
const OWN_VARIABLES = /^\$\{?(RANDOM|SECONDS|EUID|UID|HOSTNAME|HOSTTYPE|OSTYPE|MACHTYPE|SHLVL|FUNCNAME|PIPESTATUS|DIRSTACK|GROUPS|REPLY|BASH\w*|EPOCH\w+|SRANDOM)\b/;

const runs = (node) => (node.type === "command" ? commandOf(node) : null);

// What POSIX leaves out: [name, test on a node of the tree].
const NOT_POSIX = [
  ["[[ ]]", (n) => n.type === "test_command" && n.kids[0].type === "[["],
  ["(( ))", (n) => (/^(test_command|compound_statement)$/.test(n.type) && n.kids[0].type === "((") || (n.type === "subshell" && /^\(\([\w\s$+*/<>=!%-]+\)\)$/.test(n.text))],
  ["arrays", (n) => n.type === "array" || n.type === "subscript"],
  ["function keyword", (n) => isFunction(n) && n.kids[0].type === "function"],
  ["for (( ))", (n) => n.type === "c_style_for_statement"],
  ["select", (n) => n.type === "for_statement" && n.kids[0].type === "select"],
  ["<<<", (n) => n.type === "herestring_redirect"],
  ["<( ) or >( )", (n) => n.type === "process_substitution"],
  ["&>", (n) => n.type === "file_redirect" && hasKid(n, /^&>>?$/)],
  ["|&", (n) => n.type === "pipeline" && hasKid(n, /^\|&$/)],
  ["+=", (n) => n.type === "variable_assignment" && hasKid(n, /^\+=$/)],
  ["{a,b} or {1..9}", (n) => n.type === "brace_expression" || (/^(concatenation|word)$/.test(n.type) && n.parent.type !== "concatenation"
    && /(^|[^$\\])\{[^\s{}]*,[^\s{}]*\}/.test(n.text.replace(/"[^"]*"|'[^']*'/g, "")))],
  ["@( ) and similar patterns", (n) => n.type === "extglob_pattern" && /(^|[^\\])[@!+*?]\(/.test(n.text)],
  ["${x/a/b}", (n) => n.type === "expansion" && operatorIn(n, /^\/\/?[#%]?$/)],
  ["${x:1:2}", (n) => n.type === "expansion" && operatorIn(n, /^:$/)],
  ["${!x}", (n) => n.type === "expansion" && /^\$\{!\w/.test(n.text)],
  ["${x^^} or ${x,,}", (n) => n.type === "expansion" && operatorIn(n, /^(\^\^?|,,?)$/)],
  ["${x@Q}", (n) => n.type === "expansion" && operatorIn(n, /^@$/)],
  ["== in [ ]", (n) => n.type === "binary_expression" && operatorIn(n, /^==$/) && n.under(null, "test_command")?.kids[0].type === "["],
  ["-v in a test", (n) => (n.type === "unary_expression" && operatorIn(n, /^-v$/) && n.under(null, "test_command")?.kids[0].type === "[") || /^test\s+(!\s+)?-v\s/.test(n.type === "command" ? n.text : "")],
  ["trap with ERR, DEBUG, RETURN, a SIG name or lower case", (n) => runs(n)?.name === "trap" && runs(n).args.slice(1).some((a) => /^(ERR|DEBUG|RETURN|SIG\w+|[a-z]+)$/.test(a.text))],
  ['$"..."', (n) => n.type === "translated_string"],
  ["$[ ]", (n) => n.type === "arithmetic_expansion" && n.kids[0].type === "$["],
  ["++, -- or ** in $(( ))", (n) => /^(postfix|unary|binary)_expression$/.test(n.type) && operatorIn(n, /^(\+\+|--|\*\*)$/) && n.under(null, "arithmetic_expansion")],
  ["variables that only some shells set", (n) => isHole(n) && OWN_VARIABLES.test(n.text) && !/^\$\{\w+:?[-+=?]/.test(n.text)],
];
const NOT_POSIX_COMMANDS = [
  [null, /^(let|declare|typeset|source|shopt|pushd|popd|dirs|mapfile|readarray|coproc|disown|enable|caller|complete|compgen|builtin)$/, null],
  ["echo with options", /^echo$/, /^-[neE]+$/],
  ["read with options other than -r", /^read$/, /^-(?!r$|-$|r?d)\w/],
  ["printf -v", /^printf$/, /^-v/],
  ["printf %q or %( )T", /^printf$/, /%q|%\(/],
  ["export -f or -n", /^export$/, /^-[fn]/],
  ["type with options", /^type$/, /^-\w/],
  ["wait -n", /^wait$/, /^-n/],
  ["exec -a", /^exec$/, /^-a$/],
  ["set -E or -T", /^set$/, /^-\w*[ET]/],
  ["== in test", /^test$/, /^==$/],
];
const SINCE_2024 = [
  ["$'...'", (n) => n.type === "ansi_c_string"],
  [";& in case", (n) => n.field === "fallthrough"],
  ["read -d", (n) => runs(n)?.name === "read" && hasOption(runs(n).args, /^-r?d/)],
];
// Each of these was run in bash 3.2.57, built from Apple's source, and fails or gives another result.
const AFTER_BASH_3 = [
  ["declare -A, -n or -g", (n) => n.type === "declaration_command" && /^(declare|typeset|local)$/.test(n.kids[0].type) && n.kids.some((k) => /^-\w*[Ang]/.test(k.text))],
  ["mapfile or readarray", (n) => /^(mapfile|readarray)$/.test(runs(n)?.name)],
  ["coproc", (n) => runs(n)?.name === "coproc"],
  ["wait -n", (n) => runs(n)?.name === "wait" && hasOption(runs(n).args, /^-n/)],
  ["read -N or -i, or read -t with a fraction", (n) => runs(n)?.name === "read" && (hasOption(runs(n).args, /^-\w*[Ni]/) || /-t ?\d*\.\d/.test(n.text))],
  ["shopt globstar, lastpipe or inherit_errexit", (n) => runs(n)?.name === "shopt" && hasOption(runs(n).args, /^(globstar|lastpipe|inherit_errexit)$/)],
  ["printf %( )T", (n) => runs(n)?.name === "printf" && hasOption(runs(n).args, /%\([^)]*\)T/)],
  ["|&", (n) => n.type === "pipeline" && hasKid(n, /^\|&$/)],
  ["&>>", (n) => n.type === "file_redirect" && hasKid(n, /^&>>$/)],
  [";& or ;;& in case", (n) => n.field === "fallthrough"],
  ["${x^^} or ${x,,}", (n) => n.type === "expansion" && operatorIn(n, /^(\^\^?|,,?)$/)],
  ["${x@Q}", (n) => n.type === "expansion" && operatorIn(n, /^@$/)],
  ["${a[-1]}", (n) => n.type === "subscript" && /\[-\d+\]$/.test(n.text)],
  ["-v in a test", (n) => n.type === "unary_expression" && operatorIn(n, /^-v$/)],
  ["{fd}> redirection", (n) => n.type === "redirected_statement" && /\{\w+\}[<>]/.test(n.text.slice(0, 200)) && commandOf(n)?.name === "exec"],
  ["BASHPID or EPOCHSECONDS", (n) => isHole(n) && /^\$\{?(BASHPID|EPOCH\w+)/.test(n.text)],
];

/** First place and number of uses of every construct in the table. */
function uses(file, table) {
  const found = new Map();
  const add = (label, node) => { found.set(label, { node: found.get(label)?.node ?? node, count: (found.get(label)?.count ?? 0) + 1 }); };
  const nodes = [...walk(file.root)];
  for (const [label, test] of table) for (const n of nodes) if (test(n)) add(label, n);
  if (table !== NOT_POSIX) return found;
  const setHere = new Set(nodes.filter((n) => n.type === "variable_assignment").map((n) => n.part("name")?.text));
  const own = found.get("variables that only some shells set");
  if (own && setHere.has(OWN_VARIABLES.exec(own.node.text)?.[1])) found.delete("variables that only some shells set");
  for (const c of [file.top, ...file.units].flatMap((u) => u.commands)) {
    if (file.functions.has(c.name)) continue;
    for (const [label, name, option] of NOT_POSIX_COMMANDS) {
      if (name.test(c.name) && (!option || hasOption(c.args, option))) add(label ?? c.name, c.node);
    }
  }
  return found;
}

function checkPortable(file, report) {
  const times = ({ count }) => (count > 1 ? ` (${count} times)` : "");
  if (/^(bash|ksh|mksh)$/.test(file.shell)) {
    if (file.shell === "bash") {
      for (const [label, use] of uses(file, AFTER_BASH_3)) report.review(10, use.node, `${label}${times(use)}: not in bash 3.2, the version macOS ships`);
      const list = [...walk(file.root)].find((n) => n.type === "expansion" && /^\$\{\w+\[[@*]\]\}$/.test(n.text));
      if (list && file.nounset) report.review(10, list, `${list.text} with set -u: bash 3.2, the version macOS ships, stops here when the array is empty`);
    }
    if (file.inside) return;
    const list = [...uses(file, NOT_POSIX), ...uses(file, SINCE_2024)].map(([label, use]) => `${label} line ${use.node.row}${times(use)}`);
    report.notes.push(`${file.name}: written for ${file.shell}. ${list.length > 0 ? `To run it with sh, replace: ${list.join("; ")}` : "Found nothing that sh lacks"}`);
    return;
  }
  // Without a #! line, or at the other end of ssh, the shell is not known.
  const level = file.shell ? "violation" : "review";
  for (const [label, use] of uses(file, NOT_POSIX)) report[level](10, use.node, `not POSIX: ${label}${times(use)}`);
  for (const [label, use] of uses(file, SINCE_2024)) report.review(10, use.node, `${label}${times(use)}: in POSIX since 2024, but dash 0.5.12 does not know it`);
}

// ---------------------------------------------------------------- main

function firstLine(name) {
  const handle = fs.openSync(name, "r");
  const buffer = Buffer.alloc(120);
  const size = fs.readSync(handle, buffer, 0, buffer.length, 0);
  fs.closeSync(handle);
  return buffer.toString("latin1", 0, size).split("\n")[0];
}

function collectPaths(args) {
  const paths = new Set(), skipped = new Set();
  const visit = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => (a.name < b.name ? -1 : 1))) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (SKIP_DIRS.has(entry.name)) skipped.add(entry.name);
        else visit(full);
      } else if (entry.isFile() && (/\.sh$/.test(entry.name) || (!path.extname(entry.name) && SHEBANG.test(firstLine(full))))) {
        paths.add(full);
      }
    }
  };
  for (const arg of args) {
    if (!fs.existsSync(arg)) return { error: `no such file or directory: ${arg}` };
    if (fs.statSync(arg).isDirectory()) visit(arg);
    else paths.add(arg);
  }
  return { paths: [...paths], skipped };
}

async function main(args) {
  if (args.length === 0 || args[0] === "-h" || args[0] === "--help") {
    const source = fs.readFileSync(fileURLToPath(import.meta.url), "utf8");
    console.log(source.slice(source.indexOf("/*") + 3, source.indexOf("*/")).trim());
    return args.length === 0 ? 2 : 0;
  }
  const { paths, skipped, error } = collectPaths(args);
  if (error || paths.length === 0) {
    console.error(`p10sh: ${error ?? "no shell scripts found"}`);
    return 2;
  }
  await Parser.init();
  const language = await Language.load(path.join(HERE, "vendor/tree-sitter/tree-sitter-bash.wasm"));
  const report = new Report();
  // Each script, followed by the shell code that stands as text inside it.
  const zsh = paths.filter((p) => /^#!.*\bzsh\b/.test(firstLine(p)));
  for (const p of zsh) report.notes.push(`${p}: zsh, another language: not checked`);
  const files = paths.filter((p) => !zsh.includes(p))
    .flatMap((p) => withInnerCode(new SourceFile(p, fs.readFileSync(p, "utf8"), language), language));
  const scripts = files.filter((f) => !f.inside);
  const functions = new Map();
  for (const u of scripts.flatMap((f) => f.units)) functions.set(u.name, [...(functions.get(u.name) ?? []), u]);
  let asserts = 0, branches = 0;
  for (const file of files) {
    for (const unit of [file.top, ...file.units]) {
      checkJumps(unit, report);
      checkLoops(unit, report);
      checkWaits(unit, report);
      checkMemory(unit, report);
      checkStatus(unit, report);
      branches += checkDynamic(unit, report);
      checkIndirection(unit, report);
      checkOtherCode(unit, report);
      if (file.inside) continue;
      checkLength(unit, report);
      asserts += checkAssertions(unit, report);
      checkParams(unit, report);
    }
    checkPortable(file, report);
    if (!file.inside || file.shebang) checkFile(file, report);
    if (file.inside) {
      checkText(file, report);
      continue;
    }
    checkScope(file, report);
    checkSwitchedOff(file, report);
    checkSilencers(file, report);
    if (file.handover) report.notes.push(`${file.name}: not shell after line ${file.handover.row}, which starts ${file.handover.to} with this file: not checked`);
    if (file.zshInside.length > 0) report.notes.push(`${file.name}: zsh code at line ${file.zshInside.join(", ")}: not checked`);
    if (file.unread.length > 0) {
      const zshWords = /^\s*(setopt|unsetopt|zmodload|autoload|zstyle|compdef|emulate)\b|\$\{\([\w@%]+\)|\$\{?\w*:[aht]\b/m.test(file.source) ? " (zsh?)" : "";
      report.notes.push(`${file.name}: read only in part, syntax not understood${zshWords} at line ${[...new Set(file.unread)].slice(0, 5).join(", ")}`);
    }
  }
  checkRecursion({ functions }, files, report);
  if (skipped.size > 0) report.notes.push(`skipped folders: ${[...skipped].join(", ")}`);
  for (const { node, name, checker } of report.otherCode) {
    report.notes.push(`${node.file.name}:${node.row}: ${name} code is not checked here: ${checker ? `save it to a file and use ${checker}` : "read it yourself"}`);
  }
  // A file without functions is one function: its top-level code.
  const units = scripts.reduce((n, f) => n + (f.units.length || (f.top.commands.length > 0 ? 1 : 0)), 0);
  const unread = zsh.length > 0 || files.some((f) => f.zshInside.length > 0 || (f.unread.length > 0 && !(f.holes?.length > 0)));
  return summary(report, { files: scripts.length, inner: files.length - scripts.length, units, asserts, branches, unread });
}

function summary(report, { files, inner, units, asserts, branches, unread }) {
  const density = units ? asserts / units : 0;
  const items = [...report.items.values()].sort((a, b) => (a.file < b.file ? -1 : a.file > b.file ? 1
    : a.row - b.row || a.rule - b.rule || (a.message < b.message ? -1 : 1)));
  const totals = new Map();
  const bump = (rule, level) => { totals.set(`${rule} ${level}`, (totals.get(`${rule} ${level}`) ?? 0) + 1); };
  items.forEach((i) => bump(i.rule, i.level));
  if (units && density < MIN_ASSERTS) bump(5, "VIOLATION");
  if (branches > MAX_CONDITIONALS) bump(8, "VIOLATION");

  const out = items.map((i) => `${i.file}:${i.row}: R${i.rule} ${i.level}  ${i.message}`);
  out.push("", `Files ${files}, functions ${units}, checks ${asserts}${inner ? `, pieces of code inside text ${inner}` : ""}`);
  const verdict = (ok) => (ok ? "ok" : "VIOLATION");
  if (units) out.push(`R5 check density ${density.toFixed(2)} per function (minimum ${MIN_ASSERTS.toFixed(1)}): ${verdict(density >= MIN_ASSERTS)}`);
  out.push(`R8 branches on the operating system ${branches} (maximum ${MAX_CONDITIONALS}): ${verdict(branches <= MAX_CONDITIONALS)}`);
  let violations = 0;
  for (let rule = 1; rule <= 10; rule += 1) {
    const v = totals.get(`${rule} VIOLATION`) ?? 0, r = totals.get(`${rule} REVIEW`) ?? 0;
    violations += v;
    if (v || r) out.push(`R${rule}: ${v} violation(s), ${r} to review`);
  }
  if (report.collectionLoops) {
    out.push(`R2: ${report.collectionLoops} loop(s) over a list, arguments, files or an input accepted without proof; `
      + "they are bounded only if that is (Rule 3)");
  }
  out.push("Not checked here: R10 ShellCheck warnings, sed and jq programs, values that arrive at run time.");
  if (report.unresolved) out.push(`NOTE ${report.unresolved} command(s) chosen at run time: absence of recursion is not shown (Rule 1)`);
  report.notes.forEach((n) => out.push(`NOTE ${n}`));
  console.log(out.join("\n"));
  if (unread) return 2;
  return violations > 0 ? 1 : 0;
}

process.exitCode = await main(process.argv.slice(2));
