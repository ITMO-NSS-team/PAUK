"use strict";

// A small live demo over `Rag.ask`: POST /api/rag/ask returns the answer,
// experts and the retrieved publications/repositories. Built with DOM nodes
// only: labels and abstracts come from the graph and the LLM.

const ASK_EXAMPLES = [
  "Кто в ИТМО занимается федеративным обучением?",
  "Где в ИТМО есть код для обработки медицинских изображений?",
  "Кто занимается квантовыми вычислениями?",
  "Кто изучает коралловые рифы?",
];
const $ = id => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const link = (text, url) => (/^https?:\/\//i.test(url || "")
  ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, text)
  : text);
const score = v => (typeof v === "number" ? v.toFixed(3) : "");

function inline(text) {
  const out = [];
  const re = /\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)|\*\*([^*]+)\*\*/g;
  let last = 0;
  for (const m of text.matchAll(re)) {
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push(m[1] ? link(m[1], m[2]) : el("b", {}, m[3]));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function renderMarkdown(markdown) {
  const box = el("div", { class: "answer" });
  let list = null;
  for (const raw of markdown.split("\n")) {
    const line = raw.trim();
    if (!line) { list = null; continue; }
    const item = line.match(/^(?:[-*•]|\d+[.)])\s+(.*)$/);
    if (item) {
      if (!list) { list = el("ul"); box.append(list); }
      list.append(el("li", {}, inline(item[1])));
    } else {
      list = null;
      box.append(el("p", {}, inline(line.replace(/^#+\s*/, ""))));
    }
  }
  return box;
}

function renderPersons(persons, publications, repositories) {
  const pubTitle = new Map(publications.map(h => [h.id, h.details?.title || h.id]));
  const repoTitle = new Map(repositories.map(h => [h.id, h.details?.title || h.id]));
  return el("div", { class: "cards" }, persons.map(p => el("div", { class: "card" },
    el("div", { class: "card-head" },
      el("div", { class: "card-title" },
        link(p.label || p.id, p.url), p.is_itmo === false ? " · не ИТМО" : ""),
      el("span", { class: "score" }, score(p.score))),
    (p.departments || []).length ? el("div", { class: "card-sub" }, p.departments.join("; ")) : null,
    el("div", { class: "card-sub" },
      `работ: ${(p.publications || []).length} · репо: ${(p.repositories || []).length}`),
    (p.publications || []).length
      ? el("div", { class: "card-sub" }, (p.publications || []).map(id => pubTitle.get(id) || id).slice(0, 2).join(" · "))
      : null,
    (p.repositories || []).length
      ? el("div", { class: "card-sub" }, (p.repositories || []).map(id => repoTitle.get(id) || id).slice(0, 2).join(" · "))
      : null)));
}

function renderPublications(items) {
  return el("div", { class: "cards" }, items.map(h => {
    const d = h.details || {};
    return el("div", { class: "card" },
      el("div", { class: "card-head" },
        el("div", { class: "card-title" }, link(d.title || h.id, d.url)),
        el("span", { class: "score" }, score(h.score))),
      [d.year, d.journal].filter(Boolean).length
        ? el("div", { class: "card-sub" }, [d.year, d.journal].filter(Boolean).join(" · ")) : null,
      (d.authors || []).length ? el("div", { class: "card-sub" }, (d.authors || []).join(", ")) : null);
  }));
}

function renderRepositories(items) {
  return el("div", { class: "cards" }, items.map(h => {
    const d = h.details || {};
    return el("div", { class: "card" },
      el("div", { class: "card-head" },
        el("div", { class: "card-title" }, link(d.title || h.id, d.url)),
        el("span", { class: "score" }, score(h.score))),
      [d.stars ? `★ ${d.stars}` : null, d.description].filter(Boolean).length
        ? el("div", { class: "card-sub" }, [d.stars ? `★ ${d.stars}` : null, d.description].filter(Boolean).join(" · ")) : null,
      (d.contributors || []).length ? el("div", { class: "card-sub" }, (d.contributors || []).join(", ")) : null);
  }));
}

function renderBlock(title, content, emptyText, extraClass = "") {
  return el("section", { class: `panel ${extraClass}`.trim() },
    el("div", { class: "block-title" }, title),
    el("div", { class: "block-body" }, content || el("div", { class: "sub" }, emptyText || "пусто")));
}

function renderTrace(result) {
  const options = result.options || {};
  const parts = [
    el("div", {}, "Ключевые слова: ", el("code", {}, options.query_keywords || "нет")),
    el("div", {}, "Режим: " + [options.mode, options.profile, options.model].filter(Boolean).join(" · ")),
    el("pre", {}, JSON.stringify(result.timings || {}, null, 2)),
  ];
  return el("details", { class: "trace" }, el("summary", {}, "Параметры и тайминги"), parts);
}

function renderResult(result) {
  const out = $("ask-result");
  out.replaceChildren();
  const answer = result.answer;
  const answerBody = [];
  for (const note of result.notes || []) answerBody.push(el("div", { class: "note" }, note));
  if (answer && answer.text) {
    answerBody.push(renderMarkdown(answer.text));
  } else if (answer && answer.error) {
    answerBody.push(el("div", { class: "err" }, "Ответ LLM не получен: " + answer.error));
  } else if (result.answer === null) {
    answerBody.push(el("div", { class: "sub" }, "Ответ LLM не запрошен"));
  }
  answerBody.push(renderTrace(result));
  const persons = result.persons || [];
  const publications = result.publications || [];
  const repositories = result.repositories || [];
  out.append(el("div", { class: "result-grid" },
    renderBlock("Ответ", el("div", {}, answerBody), null, "answer-panel"),
    renderBlock(`Эксперты (${persons.length})`,
      persons.length ? renderPersons(persons, publications, repositories) : null, "эксперты не найдены"),
    renderBlock(`Публикации (${publications.length})`,
      publications.length ? renderPublications(publications) : null, "по теме ничего не найдено"),
    renderBlock(`Репозитории (${repositories.length})`,
      repositories.length ? renderRepositories(repositories) : null, "по теме ничего не найдено")));
}

async function submit(event) {
  event.preventDefault();
  const question = $("ask-input").value.trim();
  if (!question) { $("ask-status").textContent = "Введите вопрос"; return; }
  const button = $("ask-submit");
  const status = $("ask-status");
  button.disabled = true;
  status.textContent = "Ищу и думаю…";
  $("ask-result").replaceChildren();
  const payload = {
    question,
    mode: $("ask-mode").value,
    top_n: Number($("ask-top").value) || 10,
    keywords: $("ask-keywords").checked,
    abstain: $("ask-abstain").checked,
    with_answer: $("ask-answer").checked,
  };
  try {
    const res = await fetch("/api/rag/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.detail || body.error || `HTTP ${res.status}`);
    status.textContent = "";
    renderResult(body);
  } catch (err) {
    status.textContent = "";
    $("ask-result").replaceChildren(el("div", { class: "err" }, "Ошибка: " + err.message));
  } finally {
    button.disabled = false;
  }
}

function init() {
  const examples = $("ask-examples");
  examples.replaceChildren(...ASK_EXAMPLES.map(q => el("button", {
    type: "button", class: "chip",
    onclick: () => { $("ask-input").value = q; $("ask-input").focus(); },
  }, q)));
  $("ask-form").addEventListener("submit", submit);
  $("ask-input").addEventListener("keydown", ev => {
    if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); submit(ev); }
  });
  const params = new URL(location.href).searchParams;
  if (params.get("q")) $("ask-input").value = params.get("q");
}

init();
