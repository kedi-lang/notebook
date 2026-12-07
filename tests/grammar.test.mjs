import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { test } from "node:test";

import { Parser, Language, Query } from "../src/kedi_notebook/static/vendor/web-tree-sitter.js";

const staticRoot = new URL("../src/kedi_notebook/static/", import.meta.url);

test("fallback shares model keyword coloring and supports ordered computed entries", async () => {
  await Parser.init({
    locateFile: () => fileURLToPath(new URL("vendor/web-tree-sitter.wasm", staticRoot)),
  });
  const language = await Language.load(
    fileURLToPath(new URL("grammars/kedi/tree-sitter-kedi.wasm", staticRoot)),
  );
  const parser = new Parser();
  parser.setLanguage(language);
  const query = new Query(
    language,
    await readFile(new URL("grammars/kedi/highlights.scm", staticRoot), "utf8"),
  );
  const tree = parser.parse(
    "> model: openai:primary\n" +
    "> fallback: openai:backup\n" +
    "> profile: resilient:\n" +
    "  > if: `ready`:\n" +
    "    > fallback:\n" +
    "      openai:first\n" +
    "      `choose_model()`\n",
  );
  try {
    assert.equal(tree.rootNode.hasError, false);
    const captures = query.captures(tree.rootNode);
    const keywords = captures.filter((item) => item.name === "keyword").map((item) => item.node.text);
    assert.ok(keywords.includes("model"));
    assert.equal(keywords.filter((word) => word === "fallback").length, 2);
    const entries = tree.rootNode.descendantsOfType("fallback_entry");
    assert.deepEqual(entries.map((entry) => entry.childForFieldName("value").type), [
      "directive_value", "inline_python_expr",
    ]);
  } finally {
    tree.delete();
    query.delete();
    parser.delete();
  }
});

test("shipped WASM and query support capabilities and deferred Python expressions", async () => {
  await Parser.init({
    locateFile: () => fileURLToPath(new URL("vendor/web-tree-sitter.wasm", staticRoot)),
  });
  const language = await Language.load(
    fileURLToPath(new URL("grammars/kedi/tree-sitter-kedi.wasm", staticRoot)),
  );
  const parser = new Parser();
  parser.setLanguage(language);
  const query = new Query(
    language,
    await readFile(new URL("grammars/kedi/highlights.scm", staticRoot), "utf8"),
  );
  const tree = parser.parse(
    "> capability: search:\n" +
    "  > instructions: Cite the evidence.\n" +
    "  > defer: `on_demand is not None`\n" +
    "> use: search\n",
  );
  try {
    assert.equal(tree.rootNode.hasError, false);
    const captures = query.captures(tree.rootNode);
    const keywords = captures.filter((item) => item.name === "keyword").map((item) => item.node.text);
    assert.ok(keywords.includes("capability"));
    assert.ok(keywords.includes("defer"));
    assert.ok(captures.some((item) => item.name === "label" && item.node.text === "search"));
  } finally {
    tree.delete();
    query.delete();
    parser.delete();
  }
});

test("shipped WASM parses numeric type arguments and colons inside conditions", async () => {
  await Parser.init({
    locateFile: () => fileURLToPath(new URL("vendor/web-tree-sitter.wasm", staticRoot)),
  });
  const language = await Language.load(
    fileURLToPath(new URL("grammars/kedi/tree-sitter-kedi.wasm", staticRoot)),
  );
  const parser = new Parser();
  parser.setLanguage(language);
  const query = new Query(
    language,
    await readFile(new URL("grammars/kedi/highlights.scm", staticRoot), "utf8"),
  );
  const tree = parser.parse(
    "[t: Literal[1, -2.5]] = `1`\n" +
    "[f: Callable[..., int]] = `len`\n" +
    "> if: The time <t>:<f> is in the morning\n" +
    "  > show: morning\n",
  );
  try {
    assert.equal(tree.rootNode.hasError, false);
    const numbers = query
      .captures(tree.rootNode)
      .filter((item) => item.name === "number")
      .map((item) => item.node.text);
    assert.deepEqual(numbers, ["1", "-2.5"]);
  } finally {
    tree.delete();
    query.delete();
    parser.delete();
  }
});

test("shipped WASM parses and highlights references", async () => {
  await Parser.init({
    locateFile: () => fileURLToPath(new URL("vendor/web-tree-sitter.wasm", staticRoot)),
  });
  const language = await Language.load(
    fileURLToPath(new URL("grammars/kedi/tree-sitter-kedi.wasm", staticRoot)),
  );
  const parser = new Parser();
  parser.setLanguage(language);
  const query = new Query(
    language,
    await readFile(new URL("grammars/kedi/highlights.scm", staticRoot), "utf8"),
  );
  const tree = parser.parse(
    ">> Compare <<cat>> with <<image(dog.png)>> [same: bool]\n" +
    "[caption] << Describe <<cat>>.\n" +
    "> if: <<cat>> shows a cat\n" +
    "  > show: yes\n",
  );
  try {
    assert.equal(tree.rootNode.hasError, false);
    const captures = query.captures(tree.rootNode);
    const variables = captures.filter((item) => item.name === "variable").map((item) => item.node.text);
    const calls = captures.filter((item) => item.name === "function.call").map((item) => item.node.text);
    assert.deepEqual(variables.filter((text) => text === "cat"), ["cat", "cat", "cat"]);
    assert.ok(calls.includes("image"));
  } finally {
    tree.delete();
    query.delete();
    parser.delete();
  }
});

test("shipped WASM parses and highlights a package's Kedi dependencies", async () => {
  await Parser.init({
    locateFile: () => fileURLToPath(new URL("vendor/web-tree-sitter.wasm", staticRoot)),
  });
  const language = await Language.load(
    fileURLToPath(new URL("grammars/kedi/tree-sitter-kedi.wasm", staticRoot)),
  );
  const parser = new Parser();
  parser.setLanguage(language);
  const query = new Query(
    language,
    await readFile(new URL("grammars/kedi/highlights.scm", staticRoot), "utf8"),
  );
  const tree = parser.parse(
    "> package: release_tools:\n" +
    "  source: src/release_tools\n" +
    "  kedi_dependencies:\n" +
    "    hermes>=0.1\n",
  );
  try {
    assert.equal(tree.rootNode.hasError, false);
    const properties = query.captures(tree.rootNode)
      .filter((item) => item.name === "property")
      .map((item) => item.node.text);
    assert.ok(properties.includes("kedi_dependencies"));
  } finally {
    tree.delete();
    query.delete();
    parser.delete();
  }
});

test("shipped WASM reads arrows and comparisons as template text (kedi#340)", async () => {
  await Parser.init({
    locateFile: () => fileURLToPath(new URL("vendor/web-tree-sitter.wasm", staticRoot)),
  });
  const language = await Language.load(
    fileURLToPath(new URL("grammars/kedi/tree-sitter-kedi.wasm", staticRoot)),
  );
  const parser = new Parser();
  parser.setLanguage(language);
  const plain = parser.parse(
    ">> Plan: fetch -> parse, a <= b, a >= b, a <- b, a <=> b\n" +
    ">> Map <x> => <y>\n" +
    "> if: <x> >= 3\n" +
    "  > show: yes\n",
  );
  const typo = parser.parse(">> Typo <-name> here\n");
  try {
    assert.equal(plain.rootNode.hasError, false);
    assert.equal(typo.rootNode.hasError, true);
  } finally {
    plain.delete();
    typo.delete();
  }
});
