"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

test("the cost cell rounds average tokens for display without changing its data", () => {
  const app = readFileSync(join(__dirname, "app.js"), "utf8");
  const start = app.indexOf("function costCell(total)");
  const end = app.indexOf("async function loadCost()", start);
  assert.ok(start >= 0 && end > start);
  const context = {
    node: (tag, text) => ({tag, textContent: text}),
    formatCharges: amounts => "$" + amounts.USD + " USD",
    total: {
      tokens: {input_tokens: "79716.5", cached_input_tokens: "0", output_tokens: "1.5", reasoning_output_tokens: "0"},
      amounts: {USD: "0.0126981"},
      not_reported: 0,
    },
  };
  const result = vm.runInNewContext(app.slice(start, end) + "\ncostCell(total)", context);
  assert.equal(result.textContent, "$0.0126981 USD · 79,717 in · 0 cached · 2 out");
  assert.equal(context.total.tokens.input_tokens, "79716.5");
});
