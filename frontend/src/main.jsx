import React, { useEffect, useMemo, useState } from "react";
import { createRoot } from "react-dom/client";
import { AlertTriangle, Database, Download, FileUp, History, ListChecks, MessageSquare, Play, PlusCircle, RefreshCw, RotateCcw, Search, Send, ShieldCheck, Timer, UserCheck } from "lucide-react";
import "./styles.css";

const API = "http://127.0.0.1:8000";
const SAP_TABLES = ["MAPL", "PLKO", "PLPO", "CRHD", "MAST", "STKO", "STAS", "STPO"];

async function api(path, options) {
  let res;
  try {
    res = await fetch(`${API}${path}`, options);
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

      {tab === "dashboard" && <Dashboard summary={summary} report={report} rules={rules} governance={governance} />}
      {tab === "schema" && <SchemaExplorer schema={schema} />}
      {tab === "rules" && <Rules rules={rules} />}
      {tab === "create" && <CreateRule onCreated={load} />}
      {tab === "ask" && <AskAnything />}
      {tab === "governance" && <Governance governance={governance} />}
      {tab === "results" && <Results issues={issues} />}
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
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);
  const [localError, setLocalError] = useState("");

  const createRule = async () => {
    setBusy(true);
    setLocalError("");
    setResult(null);
    try {
      const payload = await api("/generate-rule-from-text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rule_text: ruleText }),
      });
      setResult(payload);
      await onCreated();
    } catch (e) {
      setLocalError(e.message);
    } finally {
      setBusy(false);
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
        <div className="formActions">
          <button className="primary" onClick={createRule} disabled={busy || !ruleText.trim()}>
            <PlusCircle size={18} /> {busy ? "Generating" : "Generate Rule"}
          </button>
          {result?.saved && <span className="saveStatus">Saved as active rule</span>}
        </div>
        {localError && <div className="error">{localError}</div>}
      </div>

      {result && (
        <>
          <div className="panel">
            <div className="ruleHeader">
              <h2>{result.name}</h2>
              <span className={`badge ${result.severity}`}>{result.severity}</span>
              <span className="badge">auto-saved</span>
            </div>
            <p>{result.description}</p>
            <p>{result.business_impact}</p>
            <div className="sourcePills">
              {result.source_fields.map((field) => <span className="badge" key={field}>{field}</span>)}
            </div>
          </div>
          <div className="panel">
            <h2>SQL</h2>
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
                  <tr>{previewColumns.map((column) => <th key={column}>{column}</th>)}</tr>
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

function OllamaControl() {
  const [info, setInfo] = useState(null);
  const [modelsPath, setModelsPath] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const refresh = async () => {
    try {
      setInfo(await api("/ollama/models"));
    } catch (e) {
      setErr(e.message);
    }
  };

  const autoDetect = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const detected = await api("/ollama/auto-detect", { method: "POST" });
      setInfo({
        available: detected.running,
        active_model: detected.active_model,
        installed_models: detected.installed_models,
        executable: detected.executable,
        models_dirs: detected.models_dirs,
      });
      const where = (detected.models_dirs || [])[0];
      setMsg(
        detected.running
          ? `Auto-detected. Model: ${detected.active_model}${where ? " · models: " + where : ""}`
          : detected.note || "Ollama not detected."
      );
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };

  // Auto-detect on load: locate Ollama, start it, list models, pick one.
  useEffect(() => {
    autoDetect();
  }, []);

  const startOllama = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const result = await api("/ollama/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ models_path: modelsPath.trim() || null }),
      });
      setMsg(result.already_running ? "Ollama already running." : result.ready ? "Ollama started and ready." : "Ollama starting…");
      await autoDetect();
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };

  const selectModel = async (model) => {
    setErr("");
    setMsg("");
    try {
      const result = await api("/ollama/model", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model }),
      });
      setMsg(`Active model: ${result.active_model}${result.warning ? " — " + result.warning : ""}`);
      await refresh();
      return result;
    } catch (e) {
      setErr(e.message);
    }
  };

  const installed = info?.installed_models || [];

  return (
    <div className="panel">
      <div className="ruleHeader">
        <h2>Ollama (local LLM)</h2>
        <span className={`badge ${info?.available ? "" : "warning"}`}>
          {info?.available ? "running" : "offline"}
        </span>
        <span className="badge">auto-detected</span>
        <button type="button" onClick={autoDetect} disabled={busy}><RefreshCw size={16} /> {busy ? "Detecting" : "Re-detect"}</button>
      </div>

      <label className="fieldLabel" htmlFor="modelSelect">Model (auto-selected — change if you like)</label>
      {installed.length ? (
        <select
          id="modelSelect"
          value={info?.active_model || ""}
          onChange={(e) => selectModel(e.target.value)}
        >
          {installed.map((m) => <option key={m} value={m}>{m}</option>)}
          {info?.active_model && !installed.includes(info.active_model) && (
            <option value={info.active_model}>{info.active_model} (active, not installed)</option>
          )}
        </select>
      ) : (
        <p className="empty">No installed models detected. Active: <strong>{info?.active_model || "?"}</strong>. Start Ollama or run <code>ollama pull qwen2.5-coder:7b</code>.</p>
      )}

      <label className="fieldLabel" htmlFor="modelsPath">
        Models folder (auto-detected — only fill to override)
      </label>
      {(info?.models_dirs || []).length > 0 && (
        <p className="empty">Detected: {(info.models_dirs || []).join(" · ")}</p>
      )}
      <input
        id="modelsPath"
        type="text"
        value={modelsPath}
        onChange={(e) => setModelsPath(e.target.value)}
        placeholder="auto — leave blank"
      />
      <div className="formActions">
        <button className="primary" onClick={startOllama} disabled={busy}>
          <Play size={16} /> {busy ? "Starting" : "Start Ollama"}
        </button>
        {info?.executable && <span className="saveStatus">found: {info.executable}</span>}
      </div>
      {msg && <p className="saveStatus">{msg}</p>}
      {err && <div className="error">{err}</div>}
    </div>
  );
}

function AskAnything() {
  const [question, setQuestion] = useState("How many BOM components have a negative quantity?");
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);
  const [localError, setLocalError] = useState("");
  const [showSql, setShowSql] = useState(false);
  const [llm, setLlm] = useState(null);

  useEffect(() => {
    api("/llm-status").then(setLlm).catch(() => setLlm({ available: false }));
  }, []);

  const ask = async () => {
    setBusy(true);
    setLocalError("");
    setResult(null);
    try {
      const payload = await api("/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question }),
      });
      setResult(payload);
    } catch (e) {
      setLocalError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const examples = [
    "How many routing operations have zero employees?",
    "List materials whose BOM components have negative quantity",
    "Which work centers appear with different employee counts?",
    "Count BOM components missing a unit of measure",
  ];

  const columns = result?.columns || [];
  const rows = result?.rows || [];

  return (
    <section className="createGrid">
      <OllamaControl />
      <div className="panel">
        <div className="ruleHeader">
          <h2>Ask Anything</h2>
          {llm && (
            <span className={`badge ${llm.available ? "" : "warning"}`}>
              {llm.available ? `LLM ready: ${llm.model}` : "Ollama offline"}
            </span>
          )}
        </div>
        <p>Ask a question in plain English. The local LLM writes a read-only query, it is safety-checked, run on the data, and answered with results. No data leaves your machine.</p>
        <label className="fieldLabel" htmlFor="question">Your question</label>
        <textarea id="question" value={question} onChange={(e) => setQuestion(e.target.value)} rows={4} />
        <div className="formActions">
          <button className="primary" onClick={ask} disabled={busy || !question.trim()}>
            <Send size={18} /> {busy ? "Thinking" : "Ask"}
          </button>
        </div>
        <div className="sourcePills">
          {examples.map((text) => (
            <button className="badge" key={text} onClick={() => setQuestion(text)} type="button">{text}</button>
          ))}
        </div>
        {!llm?.available && (
          <p className="empty">Ask Anything needs a local Ollama model. Install from ollama.com, run <code>ollama pull qwen2.5-coder:7b</code> and <code>ollama serve</code>.</p>
        )}
        {localError && <div className="error">{localError}</div>}
      </div>

      {result && (
        <>
          <div className="panel">
            <h2>Answer</h2>
            <p>{result.answer}</p>
            <div className="formActions">
              <button type="button" onClick={() => setShowSql((v) => !v)}>
                {showSql ? "Hide" : "Show"} SQL ({result.row_count} rows)
              </button>
            </div>
            {showSql && <pre>{result.sql}</pre>}
          </div>
          <div className="panel">
            <h2>Results</h2>
            <div className="tableWrap">
              <table>
                <thead>
                  <tr>{columns.map((c) => <th key={c}>{c}</th>)}</tr>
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
          </div>
        </>
      )}
    </section>
  );
}

function Governance({ governance }) {
  const rules = governance?.rules || [];
  const warnings = governance?.quality?.warnings || [];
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
        <div className="tableWrap">
          <table>
            <thead>
              <tr>
                <th>Rule</th>
                <th>Version</th>
                <th>Origin</th>
                <th>Status</th>
                <th>Created</th>
                <th>Last run</th>
                <th>Last issues</th>
                <th>Confidence</th>
                <th>Risk</th>
                <th>Source fields</th>
                <th>Warnings</th>
              </tr>
            </thead>
            <tbody>
              {rules.map((rule) => (
                <tr key={rule.rule_id}>
                  <td>{rule.rule_name}</td>
                  <td>{rule.version}</td>
                  <td>{rule.created_by === "nl_rule_agent" ? "natural language" : rule.generated ? "deterministic" : "built-in"}</td>
                  <td>{rule.status}</td>
                  <td>{rule.created_at}</td>
                  <td>{rule.last_run_at || "-"}</td>
                  <td>{rule.last_issue_count}</td>
                  <td>{rule.confidence}</td>
                  <td>{rule.automation_risk}</td>
                  <td>{(rule.source_fields || []).join(", ")}</td>
                  <td>{(rule.quality_warnings || []).map((w) => w.type).join(", ")}</td>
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

  return (
    <section className="panel">
      <div className="sectionHeader">
        <h2>Validation issues</h2>
        <button onClick={exportCsv}>
          <Download size={18} /> Export CSV
        </button>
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
