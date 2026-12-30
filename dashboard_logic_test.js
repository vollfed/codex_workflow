/* Node unit tests for actual dashboard source; does not claim DOM/browser coverage. */
const fs = require("node:fs"),
  vm = require("node:vm"),
  assert = require("node:assert/strict"),
  path = require("node:path");
const folder = fs.existsSync(path.join(__dirname, "workflow")) ? "workflow" : ".workflow";
const source = fs.readFileSync(path.join(__dirname, folder, "dashboard/app.js"), "utf8");

// Keep a small element tree so we can exercise the renderer without a browser dependency.
function element() {
  return {
    children: [],
    addEventListener() {},
    querySelectorAll: () => [],
    append(...children) {
      this.children.push(...children);
    },
    replaceChildren(...children) {
      this.children = children;
    },
  };
}
const elements = new Map();
function byId(id) {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
}
const context = vm.createContext({
  document: { getElementById: byId, createElement: element },
  Intl,
  Number,
  Math,
  Set,
  Map,
  Object,
  Date,
});
vm.runInContext(source.replace(/\nrefresh\(\);\s*$/, "\n"), context);
const run = (code) => vm.runInContext(code, context);
for (const [n, expected] of [
  [1, "1 задача"],
  [2, "2 задачи"],
  [5, "5 задач"],
  [21, "21 задача"],
  [0, "0 задач"],
  [11, "11 задач"],
  [22, "22 задачи"],
])
  assert.equal(run(`taskCount(${n})`), expected);
assert.equal(
  run(
    `sessionInput({thread_id:'new',last_input:40864,threads:{new:{last:{inputTokens:18405}},old:{last:{inputTokens:99999}}}})`,
  ),
  18405,
);
assert.equal(
  run(`sessionInput({thread_id:'new',last_input:40864,threads:{new:{last:{inputTokens:0}}}})`),
  40864,
);
assert.equal(run(`sessionInput({thread_id:'new',last_input:123,threads:{}})`), 123);
assert.equal(run(`sessionInput({thread_id:'new',last_input:0})`), null);
const format = (x) => x.replace(/[\u00a0\u202f]/g, " ");
assert.equal(format(run(`eventValue({before_input:40864})`)), "40 864");
assert.equal(
  format(run(`eventValue({before_input:40864,after_input:18405,reduction_percent:55})`)),
  "40 864 → 18 405 (−55%)",
);
assert.equal(format(run(`eventValue({before_input:100,after_input:125})`)), "100 → 125 (+25%)");
assert.equal(run(`eventValue({before_input:0,after_input:0})`), "");
assert.equal(run(`eventValue({before_input:123,after_input:0})`), "123");
assert.equal(run(`eventLabels.native_compaction`), "Codex подтвердил сжатие");
assert.equal(run('usageGroupLabel({role:"worker"}, "role")'), "Исполнитель");
assert.equal(run('usageGroupLabel({task_id_display:"0001"}, "task")'), "#0001");
assert.equal(run('usageGroupLabel({stage:"planning"}, "stage")'), "Планирование");
assert.equal(run('usageGroupLabel({model:"sample"}, "model")'), "sample");

const task = { id: "0001", title: "Test card", status: "pending", attempts: 0, depends_on: [] };
const snapshot = { project: "Test", tasks: [task], sessions: [], files: [] };
context.render(snapshot);
assert.equal(byId("metrics").children.length, 4);
assert.equal(byId("task-count").textContent, "1 задача");
assert.equal(byId("board").children[0].children[1].className, "task");
task.status = "accepted";
context.render(snapshot);
assert.equal(byId("board").children[0].children[1].className, "empty");
assert.equal(byId("board").children[3].children[1].className, "task");
console.log(
  "PASS: dashboard metrics, task lanes, usage labels, plural, current/fallback input and history",
);

context.renderLimits({
  five_hours: {
    starts_at: 1800000000,
    resets_at: 1800018000,
    observed_at: 1800001000,
    tokens: 123,
    used_percent: 36,
  },
});
const [shortWindow, weeklyWindow] = byId("limit-windows").children;
assert.equal(shortWindow.children[1].textContent, "123 ток.");
assert.match(shortWindow.children.at(-1).textContent, /36%/);
assert.match(weeklyWindow.children[1].textContent, /Нет данных/);
