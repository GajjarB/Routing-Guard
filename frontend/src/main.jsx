import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { AlertTriangle, Bot, Check, Copy, Database, Download, FileJson, FileUp, History, ListChecks, MessageSquare, Play, Power, PlusCircle, RefreshCw, RotateCcw, Search, Send, ShieldCheck, Sparkles, Timer, Trash2, User, UserCheck } from "lucide-react";
import "./styles.css";

const API = "http://127.0.0.1:8000";
const SAP_TABLES = ["MAPL", "PLKO", "PLPO", "CRHD", "MAST", "STKO", "STAS", "STPO"];

function authHeaders() {
  // Optional shared secret: only sent if the user set one (backend requires it
  // only when APP_API_KEY is configured server-side). Demo runs need nothing.
  let key = "";
  try {
    key = localStorage.getItem("appApiKey") || "";
  } catch {
    key = "";
  }
  return key ? { "X-API-Key": key } : {};
}

async function api(path, options = {}) {
  const merged = { ...options, headers: { ...authHeaders(), ...(options.headers || {}) } };
  let res;
  try {
    res = await fetch(`${API}${path}`, merged);
  } catch {
    throw new Error("Backend is not reachable. Start the app with `npm run dev`, then refresh this page.");
  }
  const text = await res.text();
  let payload = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = text;
  }
  if (!res.ok) {
    const detail = payload?.detail || payload?.message || payload;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return payload;
}

function downloadFile(filename, content, mime = "text/plain") {
  const blob = new Blob([content], { type: `${mime};charset=utf-8` });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  URL.revokeObjectURL(url);
}

function toCsv(columns, rows) {
  const escape = (value) => {
    const text = value === null || value === undefined ? "" : String(value);
    return /[",\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
  };
  const header = columns.map(escape).join(",");
  const body = rows.map((row) => columns.map((c) => escape(row[c])).join(",")).join("\n");
  return rows.length ? `${header}\n${body}` : header;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

// Turn a raw SAP-style column name into a friendly label for non-technical users.
// "Material_Description_E_MAKT_MAKTX_MAST" -> "Material description".
// Trailing ALL-CAPS tokens (SAP table/field codes) and stray single letters are
// dropped; the leading human words are kept. The raw name is still shown on hover.
function humanizeColumn(name) {
  if (!name) return name;
  const parts = String(name).split("_").filter(Boolean);
  while (parts.length > 1) {
    const last = parts[parts.length - 1];
    if (/^[A-Z0-9]{2,}$/.test(last) || /^[A-Za-z]$/.test(last)) parts.pop();
    else break;
  }
  const text = parts.join(" ").trim();
  if (!text) return name;
  return text.charAt(0).toUpperCase() + text.slice(1).toLowerCase();
}

// POST to the SSE endpoint and dispatch each `data:` event to onEvent.
// Returns the number of events seen so the caller can fall back if zero.
async function streamAsk(body, onEvent) {
  const res = await fetch(`${API}/ask/stream`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok || !res.body) {
    const text = await res.text();
    let detail = text;
    try {
      const parsed = JSON.parse(text);
      detail = parsed?.detail?.message || parsed?.detail || parsed?.message || text;
    } catch {
      /* keep raw text */
    }
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let count = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let sep;
    while ((sep = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, sep);
      buffer = buffer.slice(sep + 2);
      const dataLine = block.split("\n").find((l) => l.startsWith("data:"));
      if (!dataLine) continue;
      const payload = dataLine.slice(5).trim();
      if (!payload) continue;
      try {
        onEvent(JSON.parse(payload));
        count += 1;
      } catch {
        /* ignore malformed chunk */
      }
    }
  }
  return count;
}

function Stat({ label, value, tone }) {
  return (
    <div className={`stat ${tone || ""}`}>
      <span>{label}</span>
      <strong>{value ?? 0}</strong>
    </div>
  );
}

function App() {
  const [tab, setTab] = useState("dashboard");
  const [schema, setSchema] = useState({});
  const [rules, setRules] = useState([]);
  const [governance, setGovernance] = useState({ rules: [], quality: { warnings: [] } });
  const [report, setReport] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const load = async () => {
    setError("");
    try {
      const [schemaData, rulesData, reportData, governanceData] = await Promise.all([
        api("/schema"),
        api("/rules"),
        api("/report"),
        api("/governance"),
      ]);
      setSchema(schemaData);
      setRules(rulesData);
      setReport(reportData);
      setGovernance(governanceData);
    } catch (e) {
      setError(e.message);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const runAll = async () => {
    setBusy(true);
    setError("");
    try {
      setReport(await api("/run-all", { method: "POST" }));
      await load();
      setTab("results");
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const simulateScheduledRun = async () => {
    setBusy(true);
    setError("");
    try {
      const result = await api("/simulate-scheduled-run", { method: "POST" });
      setReport(result.generated_report);
      await load();
      setTab("dashboard");
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const demoReset = async () => {
    setBusy(true);
    setError("");
    try {
      await api("/demo-reset", { method: "POST" });
      await load();
      setTab("dashboard");
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const upload = async (event) => {
    const files = Array.from(event.target.files || []);
    if (!files.length) return;
    const form = new FormData();
    for (const file of files) {
      const name = file.name.toLowerCase();
      form.append(name.includes("cs03") || name.includes("bom") ? "bom" : "routing", file);
    }
    setBusy(true);
    setError("");
    try {
      await api("/upload", { method: "POST", body: form });
      await load();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const summary = report?.summary || {};
  const issues = report?.issues || [];

  return (
    <main>
      <header className="topbar">
        <div>
          <h1>Wieland Data Validation Agent</h1>
          <p>Self-service, read-only SAP routing/BOM validation from Databricks-style Excel exports.</p>
        </div>
        <div className="actions">
          <label className="iconButton" title="Upload CA03/CS03 Excel">
            <FileUp size={18} />
            <input type="file" multiple accept=".xlsx,.xls" onChange={upload} />
          </label>
          <button className="iconButton" title="Refresh" onClick={load}>
            <RefreshCw size={18} />
          </button>
          <button className="primary" onClick={runAll} disabled={busy}>
            <Play size={18} /> {busy ? "Running" : "Run all"}
          </button>
          <button onClick={simulateScheduledRun} disabled={busy}>
            <Timer size={18} /> Schedule sim
          </button>
          <button onClick={demoReset} disabled={busy}>
            <RotateCcw size={18} /> Demo reset
          </button>
        </div>
      </header>

      {error && <div className="error">{error}</div>}

      <nav className="tabs">
        <button className={tab === "dashboard" ? "active" : ""} onClick={() => setTab("dashboard")}><Database size={16} /> Dashboard</button>
        <button className={tab === "schema" ? "active" : ""} onClick={() => setTab("schema")}><Search size={16} /> Schema</button>
        <button className={tab === "rules" ? "active" : ""} onClick={() => setTab("rules")}><ListChecks size={16} /> Rules</button>
        <button className={tab === "create" ? "active" : ""} onClick={() => setTab("create")}><PlusCircle size={16} /> Create Rule</button>
        <button className={tab === "ask" ? "active" : ""} onClick={() => setTab("ask")}><MessageSquare size={16} /> Ask Anything</button>
        <button className={tab === "governance" ? "active" : ""} onClick={() => setTab("governance")}><History size={16} /> Governance</button>
        <button className={tab === "results" ? "active" : ""} onClick={() => setTab("results")}><AlertTriangle size={16} /> Results</button>
      </nav>

      <div className={`content ${tab === "ask" ? "contentFill" : ""}`}>
        {tab === "dashboard" && <Dashboard summary={summary} report={report} rules={rules} governance={governance} />}
        {tab === "schema" && <SchemaExplorer schema={schema} />}
        {tab === "rules" && <Rules rules={rules} />}
        {tab === "create" && <CreateRule onCreated={load} />}
        {tab === "ask" && <AskAnything />}
        {tab === "governance" && <Governance governance={governance} onChange={load} />}
        {tab === "results" && <Results issues={issues} />}
      </div>
    </main>
  );
}

function Dashboard({ summary, report, rules, governance }) {
  const governanceRules = governance?.rules || [];
  const builtInRules = rules.filter((r) => !r.generated).length;
  const deterministicRules = rules.filter((r) => r.generated && r.created_by !== "nl_rule_agent").length;
  const nlRules = rules.filter((r) => r.created_by === "nl_rule_agent").length;
  const latestRule = [...governanceRules]
    .filter((rule) => rule.created_at)
    .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))[0];
  return (
    <section>
      <div className="stats">
        <Stat label="Built-in rules" value={builtInRules} />
        <Stat label="Deterministic rules" value={deterministicRules} />
        <Stat label="NL rules" value={nlRules} />
        <Stat label="Active rules" value={rules.filter((r) => r.active).length} />
        <Stat label="Total issues" value={summary.total} />
        <Stat label="Critical" value={summary.critical} tone="critical" />
        <Stat label="Warnings" value={summary.warning} tone="warning" />
      </div>
      <div className="panel">
        <h2>Last run</h2>
        <p>{report?.generated_at || "No validation run yet."}</p>
      </div>
      <div className="panel">
        <h2>Latest rule created</h2>
        <p>{latestRule ? `${latestRule.rule_name} (${latestRule.created_by}, ${latestRule.created_at})` : "No rule history yet."}</p>
      </div>
      <div className="panel">
        <h2>Challenge fit</h2>
        <div className="impactGrid">
          <div className="impactItem">
            <UserCheck size={18} />
            <div>
              <strong>Business-owned validations</strong>
              <span>Plain-English ideas become governed SQL checks without Python or manual IT tickets.</span>
            </div>
          </div>
          <div className="impactItem">
            <ShieldCheck size={18} />
            <div>
              <strong>Read-only safety</strong>
              <span>SQLGlot blocks mutation SQL; execution only reports suspected SAP master-data issues.</span>
            </div>
          </div>
          <div className="impactItem">
            <Timer size={18} />
            <div>
              <strong>Recurring reliability</strong>
              <span>Scheduled-run simulation shows how routine validations can run every Monday morning.</span>
            </div>
          </div>
          <div className="impactItem">
            <History size={18} />
            <div>
              <strong>Traceable governance</strong>
              <span>Every rule keeps source fields, confidence, risk, run history, and business action.</span>
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}

function CreateRule({ onCreated }) {
  const [ruleText, setRuleText] = useState("Find routing operations where final inspection has zero employees or zero time");
  const [author, setAuthor] = useState("business_user");
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);
  const [approving, setApproving] = useState(false);
  const [localError, setLocalError] = useState("");

  const createRule = async () => {
    setBusy(true);
    setLocalError("");
    setResult(null);
    try {
      const payload = await api("/generate-rule-from-text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rule_text: ruleText, author: author.trim() || "business_user" }),
      });
      setResult(payload);
      await onCreated();
    } catch (e) {
      setLocalError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const approveRule = async () => {
    if (!result?.rule_id) return;
    setApproving(true);
    setLocalError("");
    try {
      await api(`/rules/${result.rule_id}/activate`, { method: "POST" });
      setResult((prev) => ({ ...prev, status: "active" }));
      await onCreated();
    } catch (e) {
      setLocalError(e.message);
    } finally {
      setApproving(false);
    }
  };

  const previewRows = result?.preview_rows || [];
  const previewColumns = previewRows.length ? Object.keys(previewRows[0]) : [];

  return (
    <section className="createGrid">
      <div className="panel">
        <h2>Create validation rule</h2>
        <label className="fieldLabel" htmlFor="ruleText">Plain-English validation idea</label>
        <textarea
          id="ruleText"
          value={ruleText}
          onChange={(event) => setRuleText(event.target.value)}
          rows={7}
        />
        <label className="fieldLabel" htmlFor="ruleAuthor">Author</label>
        <input
          id="ruleAuthor"
          type="text"
          value={author}
          onChange={(event) => setAuthor(event.target.value)}
          placeholder="your name / team"
        />
        <div className="formActions">
          <button className="primary" onClick={createRule} disabled={busy || !ruleText.trim()}>
            <PlusCircle size={18} /> {busy ? "Generating" : "Generate Rule"}
          </button>
          {result?.saved && (
            <span className="saveStatus">
              Saved as {result.status === "active" ? "active" : "draft"} rule (v{result.version})
            </span>
          )}
          {result?.status === "draft" && (
            <button onClick={approveRule} disabled={approving}>
              <ShieldCheck size={16} /> {approving ? "Approving…" : "Approve & activate"}
            </button>
          )}
        </div>
        <p className="fieldHint">New rules are saved as <strong>drafts</strong> and only run after you approve them.</p>
        {localError && <div className="error">{localError}</div>}
      </div>

      {result && (
        <>
          <div className="panel">
            <div className="ruleHeader">
              <h2>{result.name}</h2>
              <span className={`badge ${result.severity}`}>{result.severity}</span>
              <span className="badge">auto-saved</span>
              <button
                type="button"
                className="ghostBtn"
                onClick={() => downloadFile(`${result.rule_id || "rule"}.json`, JSON.stringify(result, null, 2), "application/json")}
              >
                <Download size={14} /> Download rule
              </button>
            </div>
            <p>{result.description}</p>
            <p>{result.business_impact}</p>
            <div className="sourcePills">
              {result.source_fields.map((field) => <span className="badge" key={field}>{field}</span>)}
            </div>
          </div>
          <div className="panel">
            <div className="sectionHeader">
              <h2>SQL</h2>
              <CopyButton text={result.sql.trim()} label="Copy SQL" />
            </div>
            <pre>{result.sql.trim()}</pre>
          </div>
          <div className="panel">
            <h2>Quality warnings</h2>
            <div className="warningList">
              {result.quality_warnings.map((warning, index) => (
                <div className="warningRow" key={`${warning.type}-${index}`}>
                  <span className="badge warning">{warning.type}</span>
                  <strong>{(warning.rule_ids || []).join(" / ")}</strong>
                  <span>{warning.message}</span>
                </div>
              ))}
              {!result.quality_warnings.length && <p>No quality warnings.</p>}
            </div>
          </div>
          <div className="panel">
            <h2>Preview rows</h2>
            <div className="tableWrap">
              <table>
                <thead>
                  <tr>{previewColumns.map((column) => <th key={column} title={column}>{humanizeColumn(column)}</th>)}</tr>
                </thead>
                <tbody>
                  {previewRows.map((row, index) => (
                    <tr key={index}>
                      {previewColumns.map((column) => <td key={column}>{String(row[column] ?? "")}</td>)}
                    </tr>
                  ))}
                  {!previewRows.length && (
                    <tr><td className="empty" colSpan={Math.max(previewColumns.length, 1)}>No preview rows returned.</td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </>
      )}
    </section>
  );
}

function ResultTable({ columns, rows }) {
  return (
    <div className="miniTableWrap">
      <table>
        <thead>
          <tr>{columns.map((c) => <th key={c} title={c}>{humanizeColumn(c)}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            <tr key={index}>
              {columns.map((c) => <td key={c}>{String(row[c] ?? "")}</td>)}
            </tr>
          ))}
          {!rows.length && (
            <tr><td className="empty" colSpan={Math.max(columns.length, 1)}>No rows matched.</td></tr>
          )}
        </tbody>
      </table>
    </div>
  );
}

function MetricCard({ label, value }) {
  return (
    <div className="metricCard">
      <span className="metricValue">{String(value ?? "")}</span>
      <span className="metricLabel" title={label}>{humanizeColumn(label)}</span>
    </div>
  );
}

function CopyButton({ text, label = "Copy" }) {
  const [done, setDone] = useState(false);
  const onClick = async () => {
    if (await copyText(text)) {
      setDone(true);
      setTimeout(() => setDone(false), 1400);
    }
  };
  return (
    <button type="button" className="ghostBtn" onClick={onClick}>
      {done ? <Check size={14} /> : <Copy size={14} />} {done ? "Copied" : label}
    </button>
  );
}

function ChatMessage({ message }) {
  const isUser = message.role === "user";
  const columns = message.columns || [];
  const rows = message.rows || [];
  const stamp = message.ts || Date.now();
  const hasData = !isUser && !message.error && message.sql;
  const streaming = !!message.streaming;
  const showThinking = streaming && !message.text;
  // A single value (one row, one column) — e.g. a count — reads better as a card.
  const isMetric = hasData && columns.length === 1 && rows.length === 1;
  return (
    <div className={`msg ${isUser ? "user" : "bot"}`}>
      <div className={`avatar ${isUser ? "user" : "bot"}`}>
        {isUser ? <User size={17} /> : <Bot size={17} />}
      </div>
      <div className="msgBody">
        {!isUser && streaming && message.stage && (
          <div className="stageChip">
            <span className="stageDot" /> {message.stage}…
          </div>
        )}
        <div className={`bubble ${message.error ? "error" : ""}`}>
          {showThinking ? (
            <div className="thinking"><span></span><span></span><span></span></div>
          ) : (
            <div className="bubbleText">
              {message.error || message.text}
              {streaming && message.text ? <span className="caret" /> : null}
            </div>
          )}
        </div>
        {hasData && !streaming && (
          <div className="answerCaption">
            Based on your routing &amp; BOM data — {message.rowCount ?? rows.length} record(s) found.
          </div>
        )}
        {hasData && !streaming && columns.length > 0 && (
          isMetric ? (
            <MetricCard label={columns[0]} value={rows[0][columns[0]]} />
          ) : (
            <div className="resultBlock">
              <ResultTable columns={columns} rows={rows} />
            </div>
          )
        )}
        {hasData && !streaming && (
          <div className="msgActions">
            <CopyButton text={message.text} label="Copy answer" />
            {columns.length > 0 && (
              <>
                <button
                  type="button"
                  className="ghostBtn"
                  onClick={() => downloadFile(`ask-result-${stamp}.csv`, toCsv(columns, rows), "text/csv")}
                >
                  <Download size={14} /> CSV
                </button>
                <button
                  type="button"
                  className="ghostBtn"
                  onClick={() =>
                    downloadFile(
                      `ask-result-${stamp}.json`,
                      JSON.stringify({ question: message.question, sql: message.sql, answer: message.text, columns, rows }, null, 2),
                      "application/json",
                    )
                  }
                >
                  <FileJson size={14} /> JSON
                </button>
              </>
            )}
          </div>
        )}
        {hasData && !streaming && message.sql && (
          <details className="msgDetails">
            <summary>Show the query (for analysts)</summary>
            <div className="sqlBlock">
              <pre>{message.sql}</pre>
              <div className="sqlBlockActions"><CopyButton text={message.sql} label="Copy SQL" /></div>
            </div>
          </details>
        )}
      </div>
    </div>
  );
}

const ASK_EXAMPLES = [
  "How many routing operations have zero employees?",
  "List materials whose BOM components have negative quantity",
  "Which work centers appear with different employee counts?",
  "Count BOM components missing a unit of measure",
];

let askMessageId = 0;

function AskAnything() {
  const [question, setQuestion] = useState("");
  const [messages, setMessages] = useState([]);
  const [busy, setBusy] = useState(false);
  const [llm, setLlm] = useState(null);
  const [modelDraft, setModelDraft] = useState("");
  const [modelBusy, setModelBusy] = useState(false);
  const [modelMsg, setModelMsg] = useState(null);
  const threadRef = useRef(null);
  const inputRef = useRef(null);

  useEffect(() => {
    api("/llm-status")
      .then((s) => {
        setLlm(s);
        setModelDraft(s.model || "");
      })
      .catch(() => setLlm({ available: false }));
  }, []);

  const applyModel = async () => {
    const next = modelDraft.trim();
    if (!next || modelBusy) return;
    setModelBusy(true);
    setModelMsg(null);
    try {
      const res = await api("/llm/model", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: next }),
      });
      setLlm((prev) => ({ ...(prev || {}), model: res.active_model }));
      setModelMsg({ ok: true, text: `Now using ${res.active_model}` });
    } catch (e) {
      setModelMsg({ ok: false, text: e.message });
    } finally {
      setModelBusy(false);
    }
  };

  useEffect(() => {
    const node = threadRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [messages, busy]);

  const autoGrow = (el) => {
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 168)}px`;
  };

  const patch = (id, fields) =>
    setMessages((prev) => prev.map((m) => (m.id === id ? { ...m, ...fields } : m)));

  const send = async (text) => {
    const trimmed = (text ?? question).trim();
    if (!trimmed || busy) return;
    setQuestion("");
    if (inputRef.current) inputRef.current.style.height = "auto";
    // History from prior answered turns so follow-ups can refine.
    const history = messages
      .filter((m) => m.role === "assistant" && m.sql)
      .map((m) => ({ question: m.question, sql: m.sql }));
    setMessages((prev) => [...prev, { id: ++askMessageId, role: "user", text: trimmed }]);

    const botId = ++askMessageId;
    setMessages((prev) => [
      ...prev,
      { id: botId, role: "assistant", question: trimmed, text: "", columns: [], rows: [], streaming: true, stage: "Reading your question", ts: Date.now() },
    ]);
    setBusy(true);

    const onEvent = (evt) => {
      switch (evt.type) {
        case "stage":
          patch(botId, { stage: evt.label });
          break;
        case "sql":
          patch(botId, { sql: evt.sql });
          break;
        case "rows":
          patch(botId, { columns: evt.columns || [], rows: evt.rows || [], rowCount: evt.row_count });
          break;
        case "answer_delta":
          setMessages((prev) => prev.map((m) => (m.id === botId ? { ...m, text: (m.text || "") + evt.text } : m)));
          break;
        case "result":
          patch(botId, { text: evt.answer, sql: evt.sql, columns: evt.columns || [], rows: evt.rows || [], rowCount: evt.row_count, streaming: false, stage: null });
          break;
        case "error":
          patch(botId, { error: evt.message, generatedSql: evt.generated_sql, streaming: false, stage: null });
          break;
        case "done":
          patch(botId, { streaming: false, stage: null });
          break;
        default:
          break;
      }
    };

    try {
      const seen = await streamAsk({ question: trimmed, history }, onEvent);
      if (!seen) throw new Error("no stream");
    } catch (streamErr) {
      // Fallback to the non-streaming endpoint if streaming is unavailable.
      try {
        const payload = await api("/ask", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question: trimmed, history }),
        });
        patch(botId, {
          text: payload.answer,
          sql: payload.sql,
          columns: payload.columns || [],
          rows: payload.rows || [],
          rowCount: payload.row_count,
          streaming: false,
          stage: null,
        });
      } catch (e) {
        patch(botId, { error: e.message, streaming: false, stage: null });
      }
    } finally {
      setBusy(false);
      if (inputRef.current) inputRef.current.focus();
    }
  };

  const onKeyDown = (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      send();
    }
  };

  const newChat = () => {
    setMessages([]);
    setQuestion("");
    if (inputRef.current) inputRef.current.focus();
  };

  const empty = messages.length === 0;

  return (
    <section className="askChat">
      <div className="askChatHead">
        <div className="ruleHeader">
          <MessageSquare size={18} />
          <h2>Ask Anything</h2>
          {llm && (
            <span className={`badge ${llm.available ? "ok" : "warning"}`}>
              {llm.available ? `LLM: ${llm.model}` : "OpenRouter not configured"}
            </span>
          )}
        </div>
        <button type="button" onClick={newChat} disabled={busy || empty}>
          <Sparkles size={16} /> New chat
        </button>
      </div>

      <div className="modelBar">
        <label htmlFor="modelInput">Model</label>
        <input
          id="modelInput"
          type="text"
          value={modelDraft}
          onChange={(e) => setModelDraft(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && applyModel()}
          placeholder="e.g. nvidia/nemotron-3-ultra-550b-a55b:free"
          spellCheck={false}
        />
        <button
          type="button"
          onClick={applyModel}
          disabled={modelBusy || !modelDraft.trim() || modelDraft.trim() === llm?.model}
        >
          {modelBusy ? "Applying…" : "Apply"}
        </button>
        <a href="https://openrouter.ai/models?max_price=0" target="_blank" rel="noreferrer">
          Browse free models ↗
        </a>
        {modelMsg && (
          <span className={modelMsg.ok ? "modelMsg ok" : "modelMsg err"}>{modelMsg.text}</span>
        )}
      </div>

      <div className="askThread" ref={threadRef}>
        {empty ? (
          <div className="askEmpty">
            <div className="avatar bot"><Bot size={22} /></div>
            <h3>Ask anything about your routing &amp; BOM data</h3>
            <p>Ask in plain English — no codes or SQL needed. You get a clear answer plus the matching records, which you can download as CSV or JSON. Ask follow-ups to refine (e.g. “only critical”, “group by material”).</p>
            <p className="askHintLine">Tip: try “How many …”, “List materials where …”, or “Which … are missing …”.</p>
            {!llm?.available && (
              <div className="error">Needs an OpenRouter API key — get a free one at <code>openrouter.ai/keys</code> and set <code>OPENROUTER_API_KEY</code> in your <code>.env</code>.</div>
            )}
            <div className="exampleChips">
              {ASK_EXAMPLES.map((text) => (
                <button key={text} type="button" onClick={() => send(text)} disabled={busy || !llm?.available}>{text}</button>
              ))}
            </div>
          </div>
        ) : (
          messages.map((message) => <ChatMessage key={message.id} message={message} />)
        )}
      </div>

      <div className="askComposer">
        <textarea
          ref={inputRef}
          value={question}
          onChange={(e) => { setQuestion(e.target.value); autoGrow(e.target); }}
          onKeyDown={onKeyDown}
          rows={1}
          disabled={!llm?.available}
          placeholder={llm?.available ? "Ask a question…  (Enter to send, Shift+Enter for a new line)" : "Set OPENROUTER_API_KEY to start asking…"}
        />
        <button className="primary" onClick={() => send()} disabled={busy || !question.trim() || !llm?.available}>
          <Send size={18} /> {busy ? "Thinking" : "Send"}
        </button>
      </div>
    </section>
  );
}

function Governance({ governance, onChange }) {
  const rules = governance?.rules || [];
  const warnings = governance?.quality?.warnings || [];
  const [busyId, setBusyId] = useState("");
  const [actionError, setActionError] = useState("");

  const act = async (ruleId, path, options) => {
    setBusyId(ruleId);
    setActionError("");
    try {
      await api(`/rules/${ruleId}${path}`, options);
      if (onChange) await onChange();
    } catch (e) {
      setActionError(e.message);
    } finally {
      setBusyId("");
    }
  };

  const isEditable = (rule) => rule.created_by === "nl_rule_agent";

  return (
    <section>
      <div className="panel">
        <h2>Quality warnings</h2>
        <div className="warningList">
          {warnings.map((warning, index) => (
            <div className="warningRow" key={`${warning.type}-${index}`}>
              <span className="badge warning">{warning.type}</span>
              <strong>{(warning.rule_ids || []).join(" / ")}</strong>
              <span>{warning.message}</span>
            </div>
          ))}
          {!warnings.length && <p>No duplicate, overlap, or contradiction warnings.</p>}
        </div>
      </div>
      <div className="panel">
        <h2>Rule history</h2>
        {actionError && <div className="error">{actionError}</div>}
        <div className="tableWrap">
          <table>
            <thead>
              <tr>
                <th>Rule</th>
                <th>Version</th>
                <th>Origin</th>
                <th>Author</th>
                <th>Status</th>
                <th>Created</th>
                <th>Last run</th>
                <th>Last issues</th>
                <th>Source fields</th>
                <th>Warnings</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {rules.map((rule) => (
                <tr key={rule.rule_id}>
                  <td>{rule.rule_name}</td>
                  <td>{rule.version}</td>
                  <td>{rule.created_by === "nl_rule_agent" ? "natural language" : rule.generated ? "deterministic" : "built-in"}</td>
                  <td>{rule.author || "—"}</td>
                  <td><span className={`badge ${rule.status === "active" ? "ok" : "warning"}`}>{rule.status}</span></td>
                  <td>{rule.created_at}</td>
                  <td>{rule.last_run_at || "-"}</td>
                  <td>{rule.last_issue_count}</td>
                  <td>{(rule.source_fields || []).join(", ")}</td>
                  <td>{(rule.quality_warnings || []).map((w) => w.type).join(", ")}</td>
                  <td>
                    {isEditable(rule) ? (
                      <div className="rowActions">
                        {rule.status !== "active" ? (
                          <button type="button" className="ghostBtn" disabled={busyId === rule.rule_id} onClick={() => act(rule.rule_id, "/activate", { method: "POST" })}>
                            <Power size={14} /> Activate
                          </button>
                        ) : (
                          <button type="button" className="ghostBtn" disabled={busyId === rule.rule_id} onClick={() => act(rule.rule_id, "/deactivate", { method: "POST" })}>
                            <Power size={14} /> Deactivate
                          </button>
                        )}
                        <button type="button" className="ghostBtn danger" disabled={busyId === rule.rule_id} onClick={() => act(rule.rule_id, "", { method: "DELETE" })}>
                          <Trash2 size={14} /> Delete
                        </button>
                      </div>
                    ) : (
                      <span className="muted">locked</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}

function SchemaExplorer({ schema }) {
  const grouped = useMemo(() => {
    const rows = [...(schema.routing || []), ...(schema.bom || [])];
    return SAP_TABLES.reduce((acc, table) => {
      acc[table] = rows.filter((c) => c.sap_table === table);
      return acc;
    }, {});
  }, [schema]);
  return (
    <section className="schemaGrid">
      {SAP_TABLES.map((table) => (
        <div className="panel" key={table}>
          <h2>{table}</h2>
          <div className="schemaList">
            {(grouped[table] || []).map((c) => (
              <div className="schemaRow" key={c.column_name}>
                <strong>{c.sap_field}</strong>
                <span>{c.description}</span>
                <small>{c.inferred_area}</small>
              </div>
            ))}
          </div>
        </div>
      ))}
    </section>
  );
}

function Rules({ rules }) {
  return (
    <section className="rules">
      {rules.map((rule) => (
        <div className="panel" key={rule.id}>
          <div className="ruleHeader">
            <h2>{rule.name}</h2>
            <span className={`badge ${rule.severity}`}>{rule.severity}</span>
            <span className="badge">confidence: {rule.confidence}</span>
            <span className="badge">risk: {rule.automation_risk}</span>
            <span className="badge">{rule.active ? "active" : "inactive"}</span>
          </div>
          <div className="explainGrid">
            <div>
              <strong>What it checks</strong>
              <p>{rule.what_it_checks || rule.explanation}</p>
            </div>
            <div>
              <strong>Why it matters</strong>
              <p>{rule.why_it_matters || rule.business_impact || rule.explanation}</p>
            </div>
            <div>
              <strong>SAP tables/fields</strong>
              <p>{(rule.sap_fields || rule.source_fields || rule.columns || []).join(", ")}</p>
            </div>
            <div>
              <strong>Example issue</strong>
              <p>{rule.example_issue || "A source row violates this rule."}</p>
            </div>
            <div>
              <strong>Recommended action</strong>
              <p>{rule.recommended_action || "Review source SAP data through governed maintenance."}</p>
            </div>
          </div>
          <pre>{rule.sql.trim()}</pre>
        </div>
      ))}
    </section>
  );
}

function Results({ issues }) {
  const exportCsv = () => {
    window.location.href = `${API}/report/export`;
  };
  const exportJson = () => {
    downloadFile("wieland_validation_issues.json", JSON.stringify(issues, null, 2), "application/json");
  };

  return (
    <section className="panel">
      <div className="sectionHeader">
        <h2>Validation issues <span className="countPill">{issues.length}</span></h2>
        <div className="ruleHeader">
          <button onClick={exportCsv} disabled={!issues.length}>
            <Download size={18} /> Export CSV
          </button>
          <button onClick={exportJson} disabled={!issues.length}>
            <FileJson size={18} /> Export JSON
          </button>
        </div>
      </div>
      <div className="tableWrap">
        <table>
          <thead>
            <tr>
              <th>Rule</th>
              <th>Material</th>
              <th>Routing group</th>
              <th>Operation</th>
              <th>BOM/component</th>
              <th>Wrong value</th>
              <th>Expected logic</th>
              <th>SAP source</th>
              <th>Severity</th>
              <th>Confidence</th>
              <th>Risk</th>
              <th>Explanation</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {issues.map((issue, index) => (
              <tr key={`${issue.rule_id}-${index}`}>
                <td>{issue.rule_name}</td>
                <td>{issue.material_number || issue.material}</td>
                <td>{issue.routing_group || issue.routing_or_bom}</td>
                <td>{issue.operation_number}</td>
                <td>{issue.bom_component || issue.operation_or_component}</td>
                <td>{issue.wrong_value}</td>
                <td>{issue.expected_logic}</td>
                <td>{issue.source_sap_table}.{issue.source_sap_field}</td>
                <td><span className={`badge ${issue.severity}`}>{issue.severity}</span></td>
                <td>{issue.confidence}</td>
                <td>{issue.automation_risk}</td>
                <td>{issue.business_explanation}</td>
                <td>{issue.recommended_action}</td>
              </tr>
            ))}
            {!issues.length && (
              <tr>
                <td colSpan="13" className="empty">No issues loaded. Run validations.</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}

createRoot(document.getElementById("root")).render(<App />);
