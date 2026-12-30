function el(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = String(text);
  return element;
}
const $ = (id) => document.getElementById(id);
const fmt = (n) => (n === null || n === undefined ? "—" : Number(n).toLocaleString("ru-RU"));
const labels = {
  pending: "Очередь",
  running: "В работе",
  verify: "Проверка",
  reviewing: "Проверяется",
  accepted: "Готово",
  blocked: "Блок",
  rework: "Переделка",
  cancelled: "Отменено",
};
const lanes = [
  ["Очередь", ["pending"]],
  ["В работе", ["running"]],
  ["Проверка", ["verify", "reviewing"]],
  ["Готово", ["accepted"]],
  ["Требует внимания", ["blocked", "rework", "cancelled"]],
];
const plural = new Intl.PluralRules("ru-RU");
const taskCount = (n) =>
  fmt(n) + " " + { one: "задача", few: "задачи", many: "задач", other: "задачи" }[plural.select(n)];
const eventLabels = {
  native_compaction: "Codex подтвердил сжатие",
  compact: "Вход до сжатия",
  compact_observation: "Входные токены в конце двух соседних ходов",
  restart: "Перезапуск",
  checkpoint_warning: "Память не обновлена, перезапуск отложен",
};
const positiveInput = (n) => Number.isFinite(n) && n > 0;

function sessionInput(s) {
  const live = s.threads?.[s.thread_id]?.last?.inputTokens;
  // Во время сжатия сервер может сообщить ноль до следующего запроса.
  if (positiveInput(live)) return live;
  return positiveInput(s.last_input) ? s.last_input : null;
}

function eventValue(e) {
  const before = positiveInput(e.before_input),
    after = positiveInput(e.after_input);
  if (!before) return after ? fmt(e.after_input) : "";
  if (!after) return fmt(e.before_input);
  const delta = Math.round((1000 * (e.after_input - e.before_input)) / e.before_input) / 10;
  return (
    fmt(e.before_input) +
    " → " +
    fmt(e.after_input) +
    " (" +
    (delta < 0 ? "−" : delta > 0 ? "+" : "") +
    fmt(Math.abs(delta)) +
    "%)"
  );
}
let current,
  busy = false,
  timer;
const openFiles = new Set();

function bar(value, max, warn = 80) {
  const p = el("progress");
  p.max = Math.max(max, 1);
  if (value != null) p.value = Math.min(value, p.max);
  if (value >= max) p.className = "bad";
  else if ((value / max) * 100 >= warn) p.className = "warn";
  return p;
}

function metric(name, value, sub) {
  const d = el("article", "metric");
  d.append(el("p", "", name), el("strong", "", value), el("p", "", sub));
  return d;
}

function empty(msg) {
  return el("div", "empty", msg);
}

function renderFiles(d) {
  const box = $("files"),
    filter = $("file-filter").value;
  for (const row of box.querySelectorAll(".file")) {
    const path = row.querySelector(".path")?.textContent;
    if (row.querySelector("details")?.open) openFiles.add(path);
    else openFiles.delete(path);
  }
  const files = d.files.filter(
    (f) => filter === "all" || (f.tokens / f.budget) * 100 >= d.warning_percent,
  );
  box.replaceChildren();
  if (!files.length) {
    box.append(empty("Нет файлов с выбранным условием."));
    return;
  }
  for (const f of files) {
    const div = el("div", "file"),
      line = el("div", "line"),
      ratio = f.tokens / f.budget;
    line.append(
      el("span", "path", f.path),
      el(
        "span",
        "val " + (ratio >= 1 ? "bad-text" : ratio * 100 >= d.warning_percent ? "warn-text" : ""),
        fmt(f.tokens) + " / " + fmt(f.budget),
      ),
    );
    div.append(line, bar(f.tokens, f.budget, d.warning_percent));
    const det = el("details"),
      sum = el("summary", "", fmt(f.bytes) + " B · разделы"),
      ul = el("ul");
    for (const s of f.sections) ul.append(el("li", "", s.name + " — " + fmt(s.tokens)));
    det.append(sum, ul);
    det.open = openFiles.has(f.path);
    det.addEventListener("toggle", () => {
      if (det.open) openFiles.add(f.path);
      else openFiles.delete(f.path);
    });
    div.append(det);
    box.append(div);
  }
}

// Этапы работы и результаты тестов
const phases = {
  turn: "Ход агента",
  testing: "Тестирование",
  command: "Выполнение команды",
  editing: "Изменение файлов",
  reasoning: "Анализ",
  planning: "Планирование",
  responding: "Ответ агента",
  tool: "Работа с инструментом",
  research: "Поиск",
  compaction: "Сжатие",
  review: "Ревью",
};

function timeLabel(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "—"
    : date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function eventTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "—"
    : date.toLocaleString("ru-RU", {
        day: "2-digit",
        month: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
}

function duration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "—";
  const n = Math.floor(seconds),
    h = Math.floor(n / 3600),
    m = Math.floor(n / 60) % 60,
    s = n % 60;
  return (h ? h + " ч " : "") + (h || m ? m + " мин " : "") + s + " с";
}

function elapsedTask(task) {
  if (!task.started_at) return null;
  let seconds = (task.execution_seconds || 0) + (task.review_seconds || 0);
  const start =
    task.status === "running"
      ? task.attempt_started_at
      : task.status === "reviewing"
        ? task.review_started_at
        : null;
  if (start) seconds += Math.max(0, (Date.now() - Date.parse(start)) / 1000);
  return seconds;
}

function actionLabel(s) {
  const action = s.last_action;
  if (!action) return "Нет событий";
  if (action === "session_started") return "Сессия запущена";
  if (action === "turn_started") return "Ход начат";
  if (action === "turn_completed") return "Ход завершён";
  const phase = phases[s.activity_phase] || s.activity_phase || "Действие";
  return (
    phase +
    (action.endsWith("_completed")
      ? " · завершено"
      : action.endsWith("_started")
        ? " · начато"
        : "")
  );
}

function testsSummary(s) {
  const t = s?.test_progress;
  if (!t) return null;
  const counts = t.seen?.length || 0,
    known = counts - (t.unparsed || 0);
  return {
    text:
      known > 0
        ? "Тесты: " +
          fmt(t.passed) +
          " прошли / " +
          fmt(t.failed) +
          " провалены" +
          (t.skipped ? " / " + fmt(t.skipped) + " пропущены" : "")
        : "Тесты: точный счётчик неизвестен",
    detail:
      "Команды: " +
      fmt(t.runs_ok) +
      " OK / " +
      fmt(t.runs_failed) +
      " с ошибкой" +
      (t.runs_unknown ? " · " + fmt(t.runs_unknown) + " без статуса" : "") +
      (t.unparsed ? " · " + fmt(t.unparsed) + " без итоговых чисел" : ""),
  };
}

function appendSessionActivity(div, s, compact = false) {
  if (s?.last_activity_at) {
    div.append(el("p", "agent-action", (compact ? "" : "Этап: ") + actionLabel(s)));
    div.append(
      el(
        "p",
        "",
        "Последняя активность: " +
          timeLabel(s.last_activity_at) +
          (s.active && Number.isFinite(s.activity_age_seconds)
            ? " · " + duration(s.activity_age_seconds) + " назад"
            : ""),
      ),
    );
  }
  if (s?.inactive_warning)
    div.append(
      el(
        "p",
        "warn-text activity-warning",
        "Нет наблюдаемых событий " +
          duration(s.activity_age_seconds) +
          ". Это не обязательно зависание.",
      ),
    );
  const tests = testsSummary(s);
  if (tests) {
    div.append(el("p", "test-counts", tests.text), el("p", "", tests.detail));
  }
}

// Лента событий
const activityLabels = {
  reset_five_hours: "Codex подтвердил смену периода · 5 часов",
  reset_week: "Codex подтвердил смену периода · неделя",
  task_created: "Создана задача",
  worker_started: "Worker начал задачу",
  worker_completed: "Worker завершил задачу",
  review_started: "Master начал ревью",
  master_reviewed: "Master завершил ревью",
  retry_queued: "Повторная попытка поставлена в очередь",
  worker_escalated: "Worker: эскалация модели",
  worker_blocked: "Worker заблокирован",
  task_blocked: "Задача заблокирована",
  task_returned: "Задача возвращена в очередь",
  task_rework: "Задача отправлена на доработку",
  task_cancelled: "Задача отменена",
  task_accepted: "Задача принята вручную",
  review_error: "Ошибка ревью",
  dispatch_error: "Ошибка API / протокола",
  requirements_revised: "Обновлены требования",
  draft_ready: "Master подготовил черновик",
  project_initialized: "Память проекта инициализирована",
  native_compaction: "Codex подтвердил сжатие",
  restart: "Новый чат",
  checkpoint_warning: "Перезапуск отложен",
  settings_saved: "Настройки сохранены",
  tests_completed: "Тестовая команда завершена",
};
let activitySignature = "";

function renderActivity(events) {
  const box = $("activity-log"),
    list = events || [],
    sig = JSON.stringify(list);
  if (sig === activitySignature) return;
  activitySignature = sig;
  const scroll = box.scrollTop;
  box.replaceChildren();
  $("last-event-time").textContent = list.length ? "Последнее: " + eventTime(list[0].time) : "—";
  if (!list.length) {
    box.append(empty("Событий пока нет."));
    return;
  }
  for (const e of list) {
    const row = el("div", "activity-row"),
      time = el("time", "", eventTime(e.time));
    time.dateTime = e.time;
    const what = el(
      "span",
      "",
      (activityLabels[e.event] || e.event) +
        (e.reset_at ? " · сброс " + eventTime(e.reset_at * 1000) : "") +
        (e.verdict
          ? " · " +
            ({ accept: "принято", rework: "доработка", blocked: "блок" }[e.verdict] || e.verdict)
          : "") +
        (e.model ? " · " + e.model : "") +
        (e.event === "tests_completed" && e.exit_code !== null && e.exit_code !== undefined
          ? " · код " + e.exit_code
          : ""),
    );
    row.append(
      time,
      what,
      el(
        "span",
        "activity-task",
        e.task_id ? "#" + e.task_id + (e.version ? " · v" + e.version : "") : e.session || "",
      ),
    );
    box.append(row);
  }
  if (scroll > 0) box.scrollTop = scroll;
}

// Один снимок /api/status обновляет все части панели.
function render(data) {
  current = data;
  $("analysis-model").textContent =
    "Мастер · " + (data.analysis_model || "default") + " · " + (data.analysis_effort || "default");
  $("project").textContent = data.project;
  $("tokenizer").textContent = data.tokenizer + " · локальная оценка, не лимит подписки";

  renderMetrics(data);
  renderLimits(data.limit_windows);
  renderBoard(data);
  renderActivity(data.activity_events);
  renderFiles(data);
  renderSessions(data);
  renderTotals(data);
  renderUsage(data);
  renderHistory(data);
}

function renderMetrics(data) {
  const active = data.sessions.filter((s) => s.active).length;
  const accepted = data.tasks.filter((t) => t.status === "accepted").length;
  const over = data.files.filter((f) => f.tokens >= f.budget).length;
  $("metrics").replaceChildren(
    metric("Активные сессии", fmt(active), data.sessions.length + " сохранено"),
    metric("Задачи приняты", accepted + " / " + data.tasks.length, "После проверки"),
    metric(
      "Токены в файлах",
      fmt(data.files.reduce((a, f) => a + f.tokens, 0)),
      over + " сверх бюджета · оценка",
    ),
    metric(
      "Токены проекта · всё время",
      data.observed_threads ? fmt(data.totals.totalTokens) : "—",
      "Наблюдаемые сессии",
    ),
  );
}

function renderLimits(windows = {}) {
  const box = $("limit-windows");
  box.replaceChildren();
  for (const [key, title] of [
    ["five_hours", "5 часов"],
    ["week", "Неделя"],
  ]) {
    const period = windows[key];
    const card = el("article", "metric");
    card.append(el("h3", "", title));
    if (!period) {
      card.append(el("p", "", "Нет данных о границах периода от Codex"));
      box.append(card);
      continue;
    }
    const start = eventTime(period.starts_at * 1000);
    card.append(
      el("strong", "", fmt(period.tokens) + " ток."),
      el("p", "", "В проекте с " + start + (period.partial ? " · неполная история" : "")),
    );
    if (period.resets_at) {
      card.append(el("p", "", "Следующий сброс · " + eventTime(period.resets_at * 1000)));
      if (period.used_percent != null) {
        card.append(
          bar(period.used_percent, 100),
          el(
            "p",
            "",
            "Лимит аккаунта · использовано " +
              fmt(period.used_percent) +
              "% на " +
              eventTime(period.observed_at * 1000),
          ),
        );
      }
    } else {
      card.append(el("p", "warn-text", "Сброс по расписанию · ждём подтверждения Codex"));
    }
    box.append(card);
  }
}

function renderBoard(data) {
  $("task-count").textContent = taskCount(data.tasks.length);
  const board = $("board");
  board.replaceChildren();
  for (const [name, statuses] of lanes) {
    const list = data.tasks.filter((t) => statuses.includes(t.status)),
      lane = el("article", "lane"),
      head = el("div", "lane-head");
    head.append(el("span", "", name), el("span", "", list.length));
    lane.append(head);
    for (const t of list) {
      lane.append(taskCard(t, data.sessions));
    }
    if (!list.length) lane.append(empty("Нет задач"));
    board.append(lane);
  }
}

function taskCard(task, sessions) {
  const card = el("div", "task");
  card.append(
    el(
      "span",
      "tag",
      "#" + task.id + " · v" + (task.requirements_version || 1) + " · " + labels[task.status],
    ),
    el("strong", "", task.title),
    el(
      "p",
      "",
      "Попытки: " +
        task.attempts +
        (task.depends_on.length ? " · зависит: " + task.depends_on.join(", ") : ""),
    ),
  );
  if (task.worker_model)
    card.append(
      el(
        "p",
        task.escalated ? "warn-text" : "",
        (task.escalated ? "Эскалация · " : "") + task.worker_model,
      ),
    );
  const elapsed = elapsedTask(task);
  if (elapsed != null) card.append(el("p", "task-duration", "В работе: " + duration(elapsed)));
  const worker = sessions.find((s) => s.key === "worker-" + task.id),
    live = sessions.find((s) => s.active && s.current_task_id === task.id);
  if (live) appendSessionActivity(card, live, true);
  else if (worker && ["verify", "accepted", "blocked", "rework"].includes(task.status)) {
    const tests = testsSummary(worker);
    if (tests) card.append(el("p", "test-counts", tests.text), el("p", "", tests.detail));
  }
  if (task.error) card.append(el("p", "error", task.error));
  const actions = el("div", "task-actions");
  const versions = el("button", "task-action", "Версии");
  versions.type = "button";
  versions.addEventListener("click", () => showVersions(task));
  actions.append(versions);
  if (!["running", "reviewing"].includes(task.status)) {
    const clarify = el("button", "task-action", "Уточнить");
    clarify.type = "button";
    clarify.addEventListener("click", () => startRevision(task));
    actions.append(clarify);
  }
  if (["verify", "accepted", "rework", "blocked"].includes(task.status)) {
    const back = el("button", "task-action", "Вернуть");
    back.type = "button";
    back.addEventListener("click", () => startReturn(task));
    actions.append(back);
  }
  card.append(actions);
  return card;
}

function renderSessions(data) {
  const sessions = $("sessions");
  sessions.replaceChildren();
  if (!data.sessions.length)
    sessions.append(empty("Нет управляемых сессий. Запустите master или run."));
  for (const s of data.sessions) {
    const div = el("div", "session"),
      line = el("div", "line"),
      last = sessionInput(s);
    line.append(
      el("strong", "", s.key + (s.active ? " · активен" : "")),
      el("span", "val", fmt(last) + " / " + fmt(data.context.soft_limit)),
    );
    div.append(
      line,
      bar(last, data.context.soft_limit),
      el(
        "p",
        "",
        "Сжатия: " +
          s.compactions +
          " · перезапуски: " +
          s.restarts +
          " · " +
          (s.model || "default"),
      ),
    );
    appendSessionActivity(div, s);
    sessions.append(div);
  }
}

function renderTotals(data) {
  const usage = $("usage");
  usage.replaceChildren();
  for (const [name, key] of [
    ["Входящие", "inputTokens"],
    ["Из них cached", "cachedInputTokens"],
    ["Без кеша", "uncachedInputTokens"],
    ["Исходящие", "outputTokens"],
    ["Из них reasoning", "reasoningOutputTokens"],
    ["Всего", "totalTokens"],
  ]) {
    const row = el("div", "usage-row");
    row.append(
      el("span", "", name),
      el(
        "strong",
        "",
        data.observed_threads
          ? fmt(
              key === "uncachedInputTokens"
                ? Math.max(0, data.totals.inputTokens - data.totals.cachedInputTokens)
                : data.totals[key],
            )
          : "—",
      ),
    );
    usage.append(row);
  }
}

function renderHistory(data) {
  const history = $("history");
  history.replaceChildren();
  const events = data.sessions
    .flatMap((s) =>
      (s.events || []).filter((e) => e.event !== "start").map((e) => ({ ...e, key: s.key })),
    )
    .sort((a, b) => b.time.localeCompare(a.time))
    .slice(0, 12);
  if (!events.length) history.append(empty("Событий пока нет."));
  for (const e of events) {
    const row = el("div", "event"),
      value = eventValue(e);
    row.append(
      el(
        "strong",
        "",
        e.key + " · " + (Object.hasOwn(eventLabels, e.event) ? eventLabels[e.event] : e.event),
      ),
      el("p", "", new Date(e.time).toLocaleString("ru-RU")),
    );
    if (value) row.append(el("p", "event-value", value));
    history.append(row);
  }
}

const stageNames = {
  analysis: "Анализ запроса",
  initialization: "Инициализация",
  planning: "Планирование",
  execution: "Исполнение",
  review: "Ревью",
  compaction: "Сжатие",
  legacy: "До обновления (без детализации)",
};

function usageGroupLabel(record, group) {
  switch (group) {
    case "task":
      return record.task_id_display ? "#" + record.task_id_display : "Без задачи";
    case "stage":
      return stageNames[record.stage] ?? record.stage;
    case "thread":
      return record.session + " · " + record.thread_id;
    case "turn":
      return record.session + " · " + (record.turn_id ?? "до обновления");
    case "role":
      return { master: "Мастер", worker: "Исполнитель" }[record.role] ?? record.role;
    default:
      return record[group] ?? "—";
  }
}

function renderUsage(d) {
  const box = $("breakdown"),
    group = $("usage-group").value,
    groups = new Map();
  const fields = [
    "inputTokens",
    "cachedInputTokens",
    "outputTokens",
    "reasoningOutputTokens",
    "totalTokens",
  ];
  for (const r of d.usage_records || []) {
    const key = usageGroupLabel(r, group);
    if (!groups.has(key)) groups.set(key, Object.fromEntries(fields.map((k) => [k, 0])));
    for (const k of fields) groups.get(key)[k] += r.usage[k] || 0;
  }
  box.replaceChildren();
  if (!groups.size) {
    box.append(empty("Нет наблюдаемых данных."));
    return;
  }
  const table = el("table", "breakdown-table"),
    head = el("thead"),
    tr = el("tr");
  for (const label of ["Группа", "Вход", "Кеш", "Без кеша", "Выход", "Reasoning", "Всего"])
    tr.append(el("th", "", label));
  head.append(tr);
  table.append(head);
  const body = el("tbody");
  for (const [key, u] of [...groups.entries()].sort(
    (a, b) => b[1].totalTokens - a[1].totalTokens,
  )) {
    const row = el("tr");
    row.append(el("th", "", key));
    for (const n of [
      u.inputTokens,
      u.cachedInputTokens,
      Math.max(0, u.inputTokens - u.cachedInputTokens),
      u.outputTokens,
      u.reasoningOutputTokens,
      u.totalTokens,
    ])
      row.append(el("td", "", fmt(n)));
    body.append(row);
  }
  table.append(body);
  box.append(table);
}

// Загрузка, редактирование и сохранение настроек
const settingGroups = [
  {
    title: "Мастер",
    section: "master",
    fields: [
      ["model", "Модель", "model"],
      ["effort", "Reasoning effort", "effort"],
    ],
  },
  {
    title: "Исполнитель и повторы",
    section: "worker",
    fields: [
      ["model", "Основная модель", "model"],
      ["effort", "Reasoning effort", "effort"],
      ["max_turns", "Максимум ходов за попытку", "int", 1],
      ["max_attempts", "Максимум попыток на версию", "int", 1],
      ["auto_retry_review", "Автоматически повторять после rework", "bool"],
      ["escalation_after_failures", "Эскалация после неудач", "int", 1],
      ["escalation_model", "Усиливающая модель (пусто — выключено)", "model"],
      ["escalation_effort", "Reasoning effort эскалации", "effort"],
    ],
  },
  {
    title: "Контекст, сжатие и новый чат",
    section: "context",
    fields: [
      ["soft_limit", "Мягкий лимит входа (токены)", "int", 1, null, "После хода — ручное сжатие."],
      [
        "hard_limit",
        "Жёсткий лимит после сжатия",
        "int",
        1,
        null,
        "Если сжатие не помогло — новый чат.",
      ],
      [
        "native_auto_compact_limit",
        "Нативный auto-compact (токены)",
        "int",
        0,
        null,
        "0 — не переопределять лимит Codex.",
      ],
      [
        "max_compactions",
        "Максимум ручных сжатий на чат",
        "int",
        0,
        null,
        "0 — новый чат при достижении мягкого лимита.",
      ],
      [
        "min_reduction_percent",
        "Минимальное уменьшение (%)",
        "number",
        0,
        100,
        "При недостаточном уменьшении выше soft limit — новый чат.",
      ],
    ],
  },
  {
    title: "Мониторинг",
    section: "monitor",
    fields: [
      ["refresh_seconds", "Автообновление (секунды)", "number", 1],
      ["warning_percent", "Предупреждение при заполнении (%)", "number", 1, 100],
      [
        "inactivity_warning_seconds",
        "Предупреждать о тишине через (сек.)",
        "int",
        1,
        null,
        "Нет наблюдаемых событий; не обязательно зависание.",
      ],
      [
        "encoding",
        "Кодировка локальной оценки токенов",
        "text",
        null,
        null,
        "Например o200k_base; при отсутствии tiktoken — UTF-8 bytes / 4.",
      ],
    ],
  },
  {
    title: "Бюджеты файлов (токены)",
    section: "budgets",
    fields: [
      "AGENTS.md",
      "PROJECT.md",
      "TREE.md",
      "DECISIONS.md",
      "MASTER_STATE.md",
      "TASK.md",
      "REQUEST.md",
      "STATE.md",
      "RESULT.md",
      "REVIEW.md",
      "META.json",
      "workflow.toml",
      "master.md",
      "worker.md",
    ].map((k) => [k, k, "int", 1]),
  },
  {
    title: "Локальный сервер",
    section: "server",
    fields: [["timeout_seconds", "Тайм-аут app-server (секунды)", "number", 1]],
  },
  {
    title: "Дашборд",
    section: "dashboard",
    fields: [["port", "HTTP-порт (после перезапуска)", "int", 1, 65535]],
  },
];
let settingsLoaded = false,
  settingsLoading = false,
  settingsSaving = false,
  settingsDirty = false,
  settingsRevision = null,
  availableModels = [];
const settingId = (section, key) => "setting-" + section + "-" + key;

function modelHints() {
  for (const [section, key, effortKey] of [
    ["master", "model", "effort"],
    ["worker", "model", "effort"],
    ["worker", "escalation_model", "escalation_effort"],
  ]) {
    const model = $(settingId(section, key)),
      hint = $(settingId(section, effortKey) + "-hint");
    if (!model || !hint) continue;
    const match = availableModels.find((m) => m.id === model.value.trim());
    hint.textContent = match
      ? "Доступно: " + match.efforts.join(", ")
      : availableModels.length && model.value.trim()
        ? "Нет в полученном каталоге."
        : "Пустое значение использует настройки Codex.";
  }
}

function renderSettings(payload) {
  settingsRevision = payload.revision;
  const values = payload.settings,
    box = $("settings-fields");
  box.replaceChildren();
  for (const group of settingGroups) {
    const panel = el("section", "settings-group"),
      grid = el("div", "settings-grid");
    panel.append(el("h3", "", group.title));
    for (const [key, name, type, min, max, help] of group.fields) {
      const field = el("div", "settings-field"),
        id = settingId(group.section, key),
        label = el("label", "", name),
        inp = el("input");
      label.htmlFor = id;
      inp.id = id;
      if (type === "bool") {
        inp.type = "checkbox";
        inp.checked = !!values[group.section][key];
        field.classList.add("settings-check");
        field.append(inp, label);
      } else {
        inp.type = type === "int" || type === "number" ? "number" : "text";
        inp.value = String(values[group.section][key] ?? "");
        if (inp.type === "number") {
          inp.step = type === "int" ? "1" : "any";
          inp.required = true;
          if (min !== null && min !== undefined) inp.min = String(min);
          if (max !== null && max !== undefined) inp.max = String(max);
        }
        if (type === "model") inp.setAttribute("list", "model-options");
        if (type === "effort") inp.setAttribute("list", "effort-options");
        field.append(label, inp);
        if (type === "effort") {
          const hint = el("p", "", "Пустое значение использует настройки Codex.");
          hint.id = id + "-hint";
          field.append(hint);
        }
      }
      if (help) field.append(el("p", "", help));
      inp.addEventListener("input", () => {
        settingsDirty = true;
        modelHints();
      });
      grid.append(field);
    }
    panel.append(grid);
    box.append(panel);
  }
  settingsLoaded = true;
  settingsDirty = false;
  $("settings-form").hidden = false;
  modelHints();
}

async function loadSettings() {
  if (settingsLoading || settingsSaving) return;
  settingsLoading = true;
  $("reload-settings").disabled = true;
  try {
    const r = await fetch("/api/settings", { cache: "no-store" });
    const data = await r.json();
    if (!r.ok) throw Error(data.error || r.status);
    renderSettings(data);
    formStatus("settings-status", "Настройки загружены.");
  } catch (err) {
    formStatus("settings-status", err.message, true);
  } finally {
    settingsLoading = false;
    $("reload-settings").disabled = false;
  }
}

function collectSettings() {
  const values = {};
  for (const group of settingGroups) {
    values[group.section] = {};
    for (const [key, , type] of group.fields) {
      const inp = $(settingId(group.section, key));
      values[group.section][key] =
        type === "bool"
          ? inp.checked
          : type === "int" || type === "number"
            ? Number(inp.value)
            : inp.value.trim();
    }
  }
  return values;
}
$("reload-settings").addEventListener("click", () => loadSettings());
$("load-models").addEventListener("click", async () => {
  const button = $("load-models");
  button.disabled = true;
  $("model-catalog-status").textContent = "Запрашиваем model/list…";
  try {
    const result = await postJson("/api/models", {});
    availableModels = result.models;
    const list = $("model-options"),
      effort = $("effort-options");
    list.replaceChildren();
    effort.replaceChildren();
    for (const m of availableModels) {
      const opt = el("option");
      opt.value = m.id;
      opt.label = m.name;
      list.append(opt);
    }
    for (const name of new Set(availableModels.flatMap((m) => m.efforts))) {
      const opt = el("option");
      opt.value = name;
      effort.append(opt);
    }
    $("model-catalog-status").textContent =
      "Моделей в каталоге: " + availableModels.length + ". Выберите ID в поле модели.";
    modelHints();
  } catch (err) {
    $("model-catalog-status").textContent = err.message;
  } finally {
    button.disabled = false;
  }
});
$("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (settingsSaving || settingsLoading) return;
  settingsSaving = true;
  $("save-settings").disabled = true;
  try {
    const values = collectSettings();
    if (values.context.hard_limit < values.context.soft_limit)
      throw Error("Жёсткий лимит должен быть не меньше мягкого.");
    const result = await postJson("/api/settings", {
      settings: values,
      revision: settingsRevision,
    });
    renderSettings(result);
    formStatus("settings-status", "Настройки сохранены. Новые запуски используют их.");
    refresh();
  } catch (err) {
    formStatus("settings-status", err.message, true);
  } finally {
    settingsSaving = false;
    $("save-settings").disabled = false;
  }
});

// Создание задач, уточнения и возврат в очередь
let analyzing = false,
  enqueuing = false,
  returning = false,
  revision = null,
  preparedRevision = null,
  returnTarget = null;

function showTab(name) {
  for (const n of ["kanban", "analysis", "settings"]) {
    const selected = n === name,
      tab = $("tab-" + n);
    tab.classList.toggle("active", selected);
    tab.setAttribute("aria-selected", String(selected));
    $(n + "-panel").hidden = !selected;
  }
  if (name === "settings" && !settingsLoaded && !settingsLoading) loadSettings();
}

function startRevision(task) {
  if (analyzing || enqueuing) {
    formStatus("analysis-status", "Дождитесь завершения текущего запроса.");
    showTab("analysis");
    return;
  }
  revision = { id: task.id, version: task.requirements_version || 1, title: task.title };
  preparedRevision = null;
  $("revision-context").hidden = false;
  $("revision-label").textContent = "#" + task.id + " · v" + revision.version + " · " + task.title;
  $("analysis-heading").textContent = "Уточнение требований";
  $("analysis-subtitle").textContent =
    "Мастер подготовит новую версию задания на основе вашего уточнения.";
  $("user-request").value = "";
  $("user-request").placeholder = "Что нужно уточнить или изменить в требованиях?";
  $("analyze-button").textContent = "Подготовить новую версию";
  $("enqueue-button").textContent = "Сохранить версию и вернуть в очередь";
  $("draft-form").hidden = true;
  formStatus("analysis-status", "");
  formStatus("enqueue-status", "");
  showTab("analysis");
}

function resetRevision() {
  revision = null;
  preparedRevision = null;
  $("revision-context").hidden = true;
  $("analysis-heading").textContent = "Анализ запроса";
  $("analysis-subtitle").textContent = "Мастер подготовит самостоятельную задачу для исполнителя.";
  $("user-request").placeholder = "Опишите цель, проблему и ограничения своими словами…";
  $("user-request").value = "";
  $("analyze-button").textContent = "Подготовить задачу";
  $("enqueue-button").textContent = "Добавить в очередь";
  $("draft-form").hidden = true;
  formStatus("analysis-status", "");
  formStatus("enqueue-status", "");
}

function openTaskAction(title) {
  $("task-action-panel").hidden = false;
  $("task-action-title").textContent = title;
  $("task-versions").hidden = true;
  $("return-form").hidden = true;
  formStatus("task-action-status", "");
}

async function showVersions(task) {
  openTaskAction("Версии требований #" + task.id);
  const box = $("task-versions");
  box.hidden = false;
  box.replaceChildren(el("p", "", "Загрузка…"));
  try {
    const r = await fetch("/api/tasks/" + encodeURIComponent(task.id) + "/versions", {
      cache: "no-store",
    });
    const data = await r.json();
    if (!r.ok) throw Error(data.error || r.status);
    box.replaceChildren();
    for (const v of data.versions) {
      const row = el("div", "version-row");
      row.append(el("strong", "", "v" + v.version + " · " + v.title));
      if (v.time) row.append(el("p", "", new Date(v.time).toLocaleString("ru-RU")));
      if (v.clarification) row.append(el("p", "", v.clarification));
      const det = el("details"),
        sum = el("summary", "", "Требования версии"),
        body = el(
          "pre",
          "version-body",
          (v.human_description || "") + "\n\nPROMPT\n" + (v.body || ""),
        );
      det.append(sum, body);
      row.append(det);
      box.append(row);
    }
  } catch (err) {
    box.replaceChildren(el("p", "bad-text", err.message));
  }
}

function startReturn(task) {
  returnTarget = task.id;
  openTaskAction("Вернуть #" + task.id + " · " + task.title);
  $("return-form").hidden = false;
  $("return-reason").value = "";
  $("return-note").textContent =
    task.status === "accepted"
      ? "Задача перестанет считаться принятой. Зависимые ожидающие задачи будут заблокированы до повторной приёмки."
      : "Замечание сохранится в REVIEW.md; запуск — обычной командой run.";
}
$("close-task-action").addEventListener("click", () => {
  $("task-action-panel").hidden = true;
});
$("cancel-revision").addEventListener("click", () => {
  if (!analyzing && !enqueuing) resetRevision();
});
$("return-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (returning || !returnTarget) return;
  returning = true;
  $("return-button").disabled = true;
  try {
    const result = await postJson("/api/return", {
      task_id: returnTarget,
      reason: $("return-reason").value,
    });
    $("task-action-panel").hidden = true;
    $("board-status").textContent = "Задача #" + result.id + " возвращена в очередь.";
    $("board-status").hidden = false;
    refresh();
  } catch (err) {
    formStatus("task-action-status", err.message, true);
  } finally {
    returning = false;
    $("return-button").disabled = false;
  }
});

function formStatus(id, message, failed = false) {
  const node = $(id);
  node.textContent = message;
  node.className = "form-status" + (failed ? " bad-text" : "");
}

async function postJson(path, data) {
  if (!current?.csrf_token) throw Error("Нет связи с локальным сервером. Дождитесь обновления.");
  const r = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Workflow-CSRF": current.csrf_token },
    body: JSON.stringify(data),
  });
  const result = await r.json();
  if (!r.ok) throw Error(result.error || "Ошибка " + r.status);
  return result;
}

function fillDraft(d) {
  $("draft-title").value = d.title;
  $("draft-description").value = d.human_description;
  $("draft-body").value = d.body;
  $("draft-priority").value = String(d.priority);
  $("draft-depends").value = d.depends_on.join(", ");
  const q = $("questions-list");
  q.replaceChildren();
  for (const question of d.questions || []) q.append(el("li", "", question));
  $("draft-questions").hidden = !d.questions?.length;
  const budget = $("draft-budget");
  budget.textContent =
    "Оценка черновика: " + fmt(d.estimated_tokens) + " / " + fmt(d.budget) + " токенов";
  budget.className = "subtle" + (d.estimated_tokens > d.budget ? " bad-text" : "");
  $("draft-form").hidden = false;
}
$("tab-kanban").addEventListener("click", () => showTab("kanban"));
$("tab-analysis").addEventListener("click", () => showTab("analysis"));
$("tab-settings").addEventListener("click", () => showTab("settings"));
$("analysis-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (analyzing || enqueuing) return;
  const request = $("user-request").value.trim();
  if (!request) return;
  analyzing = true;
  $("analyze-button").disabled = true;
  $("enqueue-button").disabled = true;
  formStatus("analysis-status", "Мастер анализирует запрос…");
  formStatus("enqueue-status", "");
  try {
    const result = await postJson("/api/analyze", { request, task_id: revision?.id });
    preparedRevision = revision
      ? {
          task_id: result.draft.task_id,
          expected_version: result.draft.expected_version,
          clarification: result.draft.clarification,
        }
      : null;
    fillDraft(result.draft);
    formStatus(
      "analysis-status",
      "Черновик готов. Проверьте и при необходимости отредактируйте его.",
    );
  } catch (err) {
    formStatus("analysis-status", err.message || "Не удалось получить черновик.", true);
  } finally {
    analyzing = false;
    $("analyze-button").disabled = false;
    $("enqueue-button").disabled = false;
  }
});
$("draft-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (enqueuing || analyzing) return;
  enqueuing = true;
  $("enqueue-button").disabled = true;
  $("analyze-button").disabled = true;
  formStatus("enqueue-status", "Создаём задачу…");
  try {
    const draft = {
      title: $("draft-title").value,
      human_description: $("draft-description").value,
      body: $("draft-body").value,
      priority: Number($("draft-priority").value),
      depends_on: $("draft-depends")
        .value.split(/[\s,]+/)
        .filter(Boolean),
    };
    const result = await postJson(preparedRevision ? "/api/revise" : "/api/tasks", {
      ...draft,
      ...preparedRevision,
    });
    const notice = preparedRevision
      ? "Задача #" + result.id + " обновлена до v" + result.version + " и возвращена в очередь."
      : "Задача #" + result.id + " добавлена в очередь.";
    resetRevision();
    $("board-status").textContent = notice;
    $("board-status").hidden = false;
    refresh();
    showTab("kanban");
  } catch (err) {
    formStatus(
      "enqueue-status",
      (err.message || "Не удалось создать задачу.") +
        " Проверьте очередь перед повторной отправкой.",
      true,
    );
  } finally {
    enqueuing = false;
    $("enqueue-button").disabled = false;
    $("analyze-button").disabled = false;
  }
});

// Обновление данных с сервера
async function refresh() {
  if (busy) return;
  busy = true;
  try {
    const r = await fetch("/api/status", { cache: "no-store" });
    if (!r.ok) throw Error(r.status);
    const d = await r.json();
    render(d);
    $("connection").textContent = "Обновлено " + new Date().toLocaleTimeString("ru-RU");
    $("dot").className = "ok";
    clearTimeout(timer);
    timer = setTimeout(refresh, Math.max(1, d.refresh_seconds) * 1000);
  } catch (e) {
    $("connection").textContent = "Нет связи · повтор…";
    $("dot").className = "fail";
    clearTimeout(timer);
    timer = setTimeout(refresh, 3000);
  } finally {
    busy = false;
  }
}
$("usage-group").addEventListener("change", () => {
  if (current) renderUsage(current);
});
$("file-filter").addEventListener("change", () => {
  if (current) renderFiles(current);
});
refresh();
