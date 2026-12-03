// Reads `{"sources": {key: code}}` on stdin and writes `{key: {ast}}` or
// `{key: {error}}` with each module's Babel AST (with source locations).
// Only parsing happens here; `js_classes.py` reads the tree.
import { readFileSync } from "node:fs";
import { parse } from "@babel/parser";

const PARSER_OPTIONS = {
  sourceType: "module",
  allowReturnOutsideFunction: true,
  plugins: ["jsx", "flow", "decorators-legacy", "classProperties", "classPrivateProperties",
    "classPrivateMethods", "exportDefaultFrom", "classStaticBlock"],
};

const input = JSON.parse(readFileSync(0, "utf-8"));
const result = {};
for (const [key, code] of Object.entries(input.sources)) {
  try {
    result[key] = { ast: parse(code, PARSER_OPTIONS).program };
  } catch (error) {
    result[key] = { error: String(error && error.message ? error.message : error) };
  }
}
process.stdout.write(JSON.stringify(result));
