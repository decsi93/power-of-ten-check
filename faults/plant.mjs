// Lists the small faults that can be planted in Swift and Dart code, as JSON for faults.py.
// Usage:  node plant.mjs FILE [FILE ...]
// Each fault is [path, line, start, end, new text, name]. Start and end are places in the file, in bytes.

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Language, Parser } from "../rules/checkers/vendor/tree-sitter/web-tree-sitter.mjs";

const VENDOR = path.join(path.dirname(fileURLToPath(import.meta.url)), "../rules/checkers/vendor/tree-sitter");
const GRAMMARS = { ".swift": "tree-sitter-swift.wasm", ".dart": "tree-sitter-dart_orchard.wasm" };
const MAX_SHOWN = 120; // characters of code in a name
const OTHER = {
  "==": "!=", "!=": "==", "===": "!==", "!==": "===", "<": ">=", "<=": ">", ">": "<=", ">=": "<", "&&": "||", "||": "&&",
  "+": "-", "-": "+", "*": "/", "/": "*", "~/": "*", "+=": "-=", "-=": "+=", "true": "false", "false": "true", "!": "",
};
const LIMITS = { "<": "<=", "<=": "<", ">": ">=", ">=": ">" };
// A comparison of whole numbers, as far as its text shows: then its limit matters too.
const COUNTS = /\.(?:count|length)\b|(?<![\w.[-])\d+(?![\w.\]])/;
const MEASURES = /\d\.\d|[/*]|time|second|duration/i;
const OPERATION = /(_expression|assignment|boolean_literal|_operator|^bang|^true|^false)$/;
const FUNCTION = /^(function_declaration|init_declaration|method_declaration|class_definition|class_declaration)$/;
const SIGNATURES = ["function_signature", "getter_signature", "setter_signature"];
const QUESTION = /^(simple_identifier|identifier|call_expression|navigation_expression|method_invocation|member_access|unconditional_assignable_selector|assignable_expression)$/;
// What tests need not notice: a check for what can't happen, a line in a log, and an annotation such as @available.
const SKIPPED = /^(assert_statement|assertion|annotation|attribute|import_\w+|comment|multiline_comment)$/;
const QUIET = /^(?:try[!?]? |await |unawaited\()*(?:\w+\.)*(?:assert\w*|precondition\w*|print|debugPrint\w*|dump|log\w*|Logger|os_log|NSLog|reportError)\b/;

/** Returns a piece of code as one short line. */
function shown(text) {
  const line = text.split(/\s+/).join(" ").trim();
  return line.length > MAX_SHOWN ? `${line.slice(0, MAX_SHOWN)}...` : line;
}

/** Returns a fault as text: the code before and after. Of a long piece of code only the line with the fault. */
function described({ node, whole, text }, source) {
  const long = whole.text.length > MAX_SHOWN && node !== whole;
  const start = long ? source.lastIndexOf("\n", node.startIndex) + 1 : whole.startIndex;
  const end = long ? source.indexOf("\n", node.endIndex) : whole.endIndex;
  const changed = source.slice(start, node.startIndex) + text + source.slice(node.endIndex, end);
  return `${shown(source.slice(start, end))} -> ${shown(changed) || "nothing"}`;
}

/** Returns the operation around an operator: a < b for <. */
function around(node) {
  const near = node.parent;
  return near !== null && near.childCount === 1 && near.parent !== null ? near.parent : near;
}

/** Returns the whole piece of code that a fault in an operator, a value, a condition or a statement is shown with, or null. */
function operator(node) {
  if (node.childCount > 0 || !Object.hasOwn(OTHER, node.text) || node.parent === null || !OPERATION.test(node.parent.type)) {
    return null;
  }
  const whole = around(node);
  const sign = (node.text === "-" || node.text === "+") && whole.childCount < 3; // -1
  const unwrapped = node.text === "!" && (node.startIndex > whole.startIndex || whole.text === "!"); // name!
  const limit = Object.hasOwn(LIMITS, node.text) && COUNTS.test(whole.text) && !MEASURES.test(whole.text);
  return sign || unwrapped ? null : { node, whole, text: limit ? LIMITS[node.text] : OTHER[node.text] };
}

/** Returns the condition of an `if` that is a plain name or call, turned around, or null. */
function condition(node) {
  const before = node.previousSibling;
  const after = node.nextSibling;
  const first = before !== null && (before.type === "if" || (before.type === "(" && before.previousSibling?.type === "if"));
  const alone = after !== null && (after.type === "{" || after.type === ")");
  return first && alone && node.parent.type === "if_statement" && QUESTION.test(node.type) && !node.text.startsWith("!")
    ? { node, whole: node, text: `!(${node.text})` } : null;
}

/** Returns a call whose result nobody uses, left out, or null. */
function statement(node) {
  const swift = /^(call_expression|try_expression|await_expression)$/.test(node.type) && node.parent?.type === "statements";
  const dart = node.type === "expression_statement" && !/^(throw|rethrow)\b/.test(node.text) && /\)\s*;$/.test(node.text);
  return (swift && node.parent.namedChildCount > 1) || dart ? { node, whole: node, text: dart ? ";" : "" } : null;
}

/** Returns the names of the class and the function that a piece of code adds to those around it. */
function named(node, names) {
  if (!FUNCTION.test(node.type)) {
    return names;
  }
  const signature = node.childForFieldName("signature")?.descendantsOfType(SIGNATURES)[0];
  const name = node.childForFieldName("name") ?? signature?.childForFieldName("name");
  return name ? [...names, name.text] : names;
}

/** Returns every fault for one file. */
function faultsIn(file, parser) {
  const source = readFileSync(file, "utf8");
  const tree = parser.parse(source);
  const waiting = [[tree.rootNode, []]];
  const found = [];
  while (waiting.length > 0) {
    const [node, above] = waiting.pop();
    if (SKIPPED.test(node.type) || (node.parent?.type !== "if_statement" && QUIET.test(node.text))) {
      continue;
    }
    const names = named(node, above);
    const fault = operator(node) ?? condition(node) ?? statement(node);
    if (fault !== null) {
      const start = Buffer.byteLength(source.slice(0, fault.node.startIndex));
      const name = `${file}: ${names.length > 0 ? `${names.join(".")}(): ` : ""}${described(fault, source)}`;
      found.push([file, fault.node.startPosition.row + 1, start, start + Buffer.byteLength(fault.node.text), fault.text, name]);
    }
    for (const child of node.children) {
      waiting.push([child, names]);
    }
  }
  return found.sort((a, b) => a[2] - b[2]);
}

await Parser.init();
const parsers = {};
const faults = [];
for (const file of process.argv.slice(2)) {
  const kind = path.extname(file);
  if (!Object.hasOwn(parsers, kind)) {
    parsers[kind] = new Parser();
    parsers[kind].setLanguage(await Language.load(path.join(VENDOR, GRAMMARS[kind])));
  }
  faults.push(...faultsIn(file, parsers[kind]));
}
process.stdout.write(JSON.stringify(faults));
