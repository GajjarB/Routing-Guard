import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { AlertTriangle, Bot, Check, Copy, Database, Download, FileJson, FileUp, History, ListChecks, Menu, MessageSquare, Mic, MicOff, Play, Power, PlusCircle, RefreshCw, RotateCcw, Search, Send, ShieldCheck, Sparkles, Timer, Trash2, User, UserCheck, Sidebar, Plus, Inbox, Shapes, Briefcase, Code, Palette, ChevronLeft, ChevronRight } from "lucide-react";
import "./styles.css";

const API = "http://127.0.0.1:8000";
const SAP_TABLES = ["MAPL", "PLKO", "PLPO", "CRHD", "MAST", "STKO", "STAS", "STPO"];

const SUGGESTED_RULES = [
  {
    id: "suggest_missing_work_center",
    name: "Missing Work Center",
    category: "Routing",
    categoryColor: "#dc2626",
    description: "Operations without a work center break capacity planning",
    rule_text: "Flag all routing operations where the work center object ID is missing or blank",
  },
  {
    id: "suggest_zero_component_qty",
    name: "Zero Component Quantity",
    category: "BOM",
    categoryColor: "#2563eb",
    description: "Zero-quantity components are ignored by MRP, causing shortages",
    rule_text: "Find all BOM components where the component quantity is zero, negative, or missing",
  },
  {
    id: "suggest_missing_uom",
    name: "Missing Unit of Measure",
    category: "BOM",
    categoryColor: "#2563eb",
    description: "Blank UoM breaks procurement and costing calculations",
    rule_text: "Find BOM items where the component unit of measure is blank or missing",
  },
  {
    id: "suggest_excessive_scrap",
    name: "Excessive Scrap %",
    category: "BOM",
    categoryColor: "#2563eb",
    description: "Scrap above 50% is almost always a data entry error",
    rule_text: "Flag BOM components where the component scrap percentage is greater than 50",
  },
  {
    id: "suggest_zero_standard_times",
    name: "Zero Standard Times",
    category: "Routing",
    categoryColor: "#dc2626",
    description: "Operations with no standard times are invisible to costing",
    rule_text: "Flag routing operations where all three standard values VGW01, VGW02, and VGW03 are zero and the operation is not a final inspection",
  },
];

const SAMPLE_RULES_DROPDOWN = [
  // ── Routing checks ──────────────────────────────────────────────────────────
  { label: "[Routing] Work center missing on operation",         text: "Find routing operations where the work center is missing or blank" },
  { label: "[Routing] Final inspection — no employees or time",  text: "Find final inspection operations (ENDPRUEFUNG) where the employee count is zero and all standard times are zero" },
  { label: "[Routing] All standard times zero (non-final ops)",  text: "Flag non-final-inspection routing operations where VGW01, VGW02, and VGW03 are all zero" },
  { label: "[Routing] Base quantity zero or missing",            text: "Find routing operations where the base quantity is zero or missing" },
  { label: "[Routing] Employee count zero (non-final ops)",      text: "Find routing operations where the employee count is zero, excluding final inspection" },
  { label: "[Routing] Employee count negative",                  text: "Find routing operations where the number of employees is negative" },
  { label: "[Routing] Employee count above 10",                  text: "Find routing operations where the employee count is greater than 10" },
  { label: "[Routing] Operation short text missing",             text: "Find routing operations where the operation text is blank or missing" },
  { label: "[Routing] Employee count inconsistent by work center", text: "Find work centers where the employee count is inconsistent across different routing groups" },
  { label: "[Routing] Base quantity inconsistent within routing group", text: "Find routing groups where the base quantity is inconsistent across operations" },
  { label: "[Routing] Standard value VGW01 above 100",           text: "Flag routing operations where the standard value VGW01 exceeds 100" },
  { label: "[Routing] Standard value VGW01 above 50",            text: "Flag routing operations where the standard value VGW01 exceeds 50" },
  // ── BOM checks ──────────────────────────────────────────────────────────────
  { label: "[BOM] Component quantity zero",                      text: "Find BOM components where the component quantity is zero" },
  { label: "[BOM] Component quantity negative",                  text: "Find BOM components where the component quantity is negative" },
  { label: "[BOM] Component quantity above 10,000",              text: "Find BOM components where the component quantity is greater than 10000" },
  { label: "[BOM] Component quantity above 1,000",               text: "Find BOM components where the component quantity exceeds 1000" },
  { label: "[BOM] Unit of measure blank or missing",             text: "Find BOM items where the unit of measure is blank or missing" },
  { label: "[BOM] Component scrap above 50%",                    text: "Find BOM components where the component scrap percentage is greater than 50" },
  { label: "[BOM] Component scrap above 25%",                    text: "Find BOM components where the component scrap percentage is greater than 25" },
  { label: "[BOM] Component scrap zero or missing",              text: "Find BOM components where the component scrap is zero" },
  { label: "[BOM] Component scrap negative",                     text: "Find BOM components where the component scrap is negative" },
  { label: "[BOM] Operation scrap above 50%",                    text: "Find BOM components where the operation scrap percentage is greater than 50" },
  { label: "[BOM] Operation scrap zero or missing",              text: "Find BOM components where the operation scrap is zero" },
  { label: "[BOM] Operation scrap negative",                     text: "Find BOM components where the operation scrap is negative" },
  { label: "[BOM] Component material number missing",            text: "Find BOM items where the component material number is missing or blank" },
];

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

function formatWarningType(type) {
  if (!type) return "";
  const normalized = type.toUpperCase().replace(/\s+/g, "_");
  const map = {
    DUPLICATE_OR_OVERLAP_RESULT_SHAPE: "Duplicate Shape",
    OVERLAP_SOURCE_FIELDS: "Shared Fields",
    REDUNDANT_RULE: "Redundant Rule",
    CONTRADICTION: "Contradiction",
  };
  if (map[normalized]) return map[normalized];
  return type.replace(/_/g, " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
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
    const detail = payload?.detail?.message || payload?.detail || payload?.message || payload;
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
  const [sidebarExpanded, setSidebarExpanded] = useState(() => {
    try {
      return localStorage.getItem("sidebarExpanded") === "true";
    } catch {
      return false;
    }
  });

  const toggleSidebar = () => {
    setSidebarExpanded((prev) => {
      const next = !prev;
      try {
        localStorage.setItem("sidebarExpanded", String(next));
      } catch {}
      return next;
    });
  };

  const [tab, setTab] = useState("dashboard");
  const [schema, setSchema] = useState({});
  const [rules, setRules] = useState([]);
  const [governance, setGovernance] = useState({ rules: [], quality: { warnings: [] } });
  const [report, setReport] = useState(null);
  const [toasts, setToasts] = useState([]);

  const addToast = (msg, type = "info") => {
    const id = Date.now() + Math.random();
    setToasts((prev) => [...prev, { id, msg, type }]);
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), 5000);
  };
  const setError = (msg) => {
    if (msg) addToast(msg, "error");
  };
  const [busy, setBusy] = useState(false);
  const [uploadResult, setUploadResult] = useState(null);
  const [initialLoading, setInitialLoading] = useState(true);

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
    const timeout = setTimeout(() => setInitialLoading(false), 6000);
    load().finally(() => {
      clearTimeout(timeout);
      setInitialLoading(false);
    });
    return () => clearTimeout(timeout);
  }, []);

  const runAll = async () => {
    setBusy(true);
    setError("");
    try {
      const res = await api("/run-all", { method: "POST" });
      const jobId = res.job_id;
      
      const poll = async () => {
        try {
          const statusRes = await api(`/status/${jobId}`);
          if (statusRes.status === "completed") {
            setReport(statusRes.report);
            await load();
            setTab("results");
            setBusy(false);
          } else if (statusRes.status === "failed") {
            setError(statusRes.error || "Job failed");
            setBusy(false);
          } else {
            setTimeout(poll, 1000);
          }
        } catch (pollErr) {
          setError(pollErr.message);
          setBusy(false);
        }
      };
      setTimeout(poll, 1000);
    } catch (e) {
      setError(e.message);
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

  const uploadFiles = async (files) => {
    if (!files.length) return;
    const fileNames = files.map((f) => `${f.name} (${(f.size / 1024).toFixed(0)} KB)`).join(", ");
    const form = new FormData();
    for (const file of files) {
      const name = file.name.toLowerCase();
      form.append(name.includes("cs03") || name.includes("bom") ? "bom" : "routing", file);
    }
    setBusy(true);
    setError("");
    setUploadResult({ uploading: true, fileNames });
    try {
      const result = await api("/upload", { method: "POST", body: form, raw: true });
      setUploadResult({ success: true, ...result });
      await load();
      setTab("dashboard");
    } catch (e) {
      setError("Upload failed: " + e.message);
      setUploadResult(null);
    } finally {
      setBusy(false);
    }
  };

  const upload = (event) => uploadFiles(Array.from(event.target.files || []));

  const [dragActive, setDragActive] = useState(false);
  const handleDrag = (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (e.type === "dragenter" || e.type === "dragover") setDragActive(true);
  };
  const handleDragLeave = (e) => {
    e.preventDefault();
    e.stopPropagation();
    setDragActive(false);
  };
  const handleDrop = (e) => {
    e.preventDefault();
    e.stopPropagation();
    setDragActive(false);
    if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
      uploadFiles(Array.from(e.dataTransfer.files));
    }
  };

  const summary = report?.summary || {};
  const issues = report?.issues || [];

  if (initialLoading) {
    return (
      <div className="loading-screen">
        <div className="loading-grid" />
        <div className="loading-content">
          <h1 className="loading-title">Routing Guard</h1>
          <p className="loading-sub">Validating SAP master data…</p>
          <div className="loading-bar-track">
            <div className="loading-bar-fill" />
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="app-container" onDragEnter={handleDrag} onDragOver={handleDrag}>
      {dragActive && (
        <div className="drag-overlay" onDragLeave={handleDragLeave} onDrop={handleDrop}>
          <FileUp size={48} />
          <h2>Drop SAP Excel files here</h2>
        </div>
      )}
      <aside className={`sidebar ${sidebarExpanded ? "expanded" : ""}`}>
        <div className="sidebar-top">
          <button 
            type="button" 
            className="sidebar-logo" 
            onClick={toggleSidebar} 
            title={sidebarExpanded ? "Collapse Navigation" : "Expand Navigation"}
          >
            <Sidebar size={20} />
          </button>
        </div>
        
        <nav className="sidebar-nav">
          <div className="nav-group top-group">
            <button 
              className={`nav-item ${tab === "dashboard" ? "active" : ""}`} 
              onClick={() => setTab("dashboard")} 
              title={sidebarExpanded ? "" : "Dashboard"}
            >
              <div className="nav-icon-wrapper">
                <Briefcase size={20} />
              </div>
              {sidebarExpanded && <span className="nav-label">Dashboard</span>}
              {!sidebarExpanded && <span className="sidebar-tooltip">Dashboard</span>}
            </button>

            <button 
              className={`nav-item ${tab === "schema" ? "active" : ""}`} 
              onClick={() => setTab("schema")} 
              title={sidebarExpanded ? "" : "Schema Explorer"}
            >
              <div className="nav-icon-wrapper">
                <Shapes size={20} />
              </div>
              {sidebarExpanded && <span className="nav-label">Schema Explorer</span>}
              {!sidebarExpanded && <span className="sidebar-tooltip">Schema Explorer</span>}
            </button>

            <button 
              className={`nav-item ${tab === "rules" ? "active" : ""}`} 
              onClick={() => setTab("rules")} 
              title={sidebarExpanded ? "" : "Rules"}
            >
              <div className="nav-icon-wrapper">
                <Inbox size={20} />
              </div>
              {sidebarExpanded && <span className="nav-label">Rules</span>}
              {!sidebarExpanded && <span className="sidebar-tooltip">Rules</span>}
            </button>

            <button 
              className={`nav-item ${tab === "create" ? "active" : ""}`} 
              onClick={() => setTab("create")} 
              title={sidebarExpanded ? "" : "Create Rule"}
            >
              <div className="nav-icon-wrapper">
                <Plus size={20} />
              </div>
              {sidebarExpanded && <span className="nav-label">Create Rule</span>}
              {!sidebarExpanded && <span className="sidebar-tooltip">Create Rule</span>}
            </button>
            
            <button 
              className={`nav-item ${tab === "ask" ? "active" : ""}`} 
              onClick={() => setTab("ask")} 
              title={sidebarExpanded ? "" : "Ask Anything"}
            >
              <div className="nav-icon-wrapper">
                <MessageSquare size={20} />
              </div>
              {sidebarExpanded && <span className="nav-label">Ask Anything</span>}
              {!sidebarExpanded && <span className="sidebar-tooltip">Ask Anything</span>}
            </button>

            <button 
              className={`nav-item ${tab === "governance" ? "active" : ""}`} 
              onClick={() => setTab("governance")} 
              title={sidebarExpanded ? "" : "Governance"}
            >
              <div className="nav-icon-wrapper">
                <Code size={20} />
              </div>
              {sidebarExpanded && <span className="nav-label">Governance</span>}
              {!sidebarExpanded && <span className="sidebar-tooltip">Governance</span>}
            </button>
            
            <button 
              className={`nav-item ${tab === "results" ? "active" : ""}`} 
              onClick={() => setTab("results")} 
              title={sidebarExpanded ? "" : "Results"}
            >
              <div className="nav-icon-wrapper">
                <ListChecks size={20} />
              </div>
              {sidebarExpanded && <span className="nav-label">Results</span>}
              {!sidebarExpanded && <span className="sidebar-tooltip">Results</span>}
            </button>
          </div>
        </nav>
      </aside>

      <div className="main-content-wrapper">
        <header className="topbar">
          <div className="topbar-container">
            <div>
              <div style={{ display: "flex", alignItems: "center", gap: "10px" }}>
                <button className="hamburger-btn" onClick={toggleSidebar}>
                  <Menu size={20} />
                </button>
                <h1>Routing Guard</h1>
              </div>
              <p className="topbar-sub">
                {tab === "dashboard" && "Overview of your validation health"}
                {tab === "schema" && "Explore SAP table structure and field mappings"}
                {tab === "rules" && "All built-in and generated validation rules"}
                {tab === "create" && "Generate a new validation rule from plain English"}
                {tab === "ask" && "Ask questions about your routing and BOM data"}
                {tab === "governance" && "Rule history, approval status, and quality warnings"}
                {tab === "results" && "Issues detected from the latest validation run"}
                {tab === "settings" && "Configure application authentication and credentials"}
              </p>
            </div>
            <div className="actions">
              <label className="iconButton" title="Upload CA03/CS03 Excel">
                <FileUp size={16} />
                <input type="file" multiple accept=".xlsx,.xls" onChange={upload} />
              </label>
              <button className="iconButton" title="Refresh data" onClick={load}>
                <RefreshCw size={16} />
              </button>
              <div className="actions-divider" />
              <button className="btn-ghost-sm" onClick={demoReset} disabled={busy} title="Reset all data for demo">
                <RotateCcw size={15} /> Reset
              </button>
              <button className="primary" onClick={runAll} disabled={busy}>
                <Play size={15} /> {busy ? "Running…" : "Run all"}
              </button>
            </div>
          </div>
        </header>

        <div className="toast-container">
          {toasts.map(t => (
            <div key={t.id} className={`toast toast-${t.type}`}>
              {t.type === "error" ? <AlertTriangle size={16} /> : <Check size={16} />}
              <span>{t.msg}</span>
              <button type="button" className="toast-close" onClick={() => setToasts(prev => prev.filter(x => x.id !== t.id))}>×</button>
            </div>
          ))}
        </div>
        {uploadResult?.uploading && (
          <div className="uploadBanner uploadBannerInfo">
            <RefreshCw size={15} className="spinIcon" />
            <span>Uploading and loading data… {uploadResult.fileNames}</span>
          </div>
        )}
        {uploadResult?.success && (
          <div className="uploadBanner uploadBannerSuccess">
            <Check size={15} />
            <span>Data loaded — {uploadResult.routing_rows} routing rows, {uploadResult.bom_rows} BOM rows</span>
            <button type="button" className="ghostBtn" onClick={() => { setTab("results"); setUploadResult(null); }}>Go to Results →</button>
            <button type="button" className="ghostBtn" onClick={() => setUploadResult(null)} aria-label="Dismiss">×</button>
          </div>
        )}

        <div className={`content ${tab === "ask" ? "contentFill" : ""}`}>
          {tab === "dashboard" && <div className="tab-fade-in"><Dashboard summary={summary} report={report} rules={rules} governance={governance} /></div>}
          {tab === "schema" && <div className="tab-fade-in"><SchemaExplorer schema={schema} /></div>}
          {tab === "rules" && <div className="tab-fade-in"><Rules rules={rules} /></div>}
          {tab === "create" && <div className="tab-fade-in"><CreateRule onCreated={load} /></div>}
          {/* AskAnything stays mounted so chat history survives tab switches. Hidden via CSS when inactive. */}
          <div style={{ display: tab === "ask" ? "contents" : "none" }}><div className="tab-fade-in-chat"><AskAnything /></div></div>
          {tab === "governance" && <div className="tab-fade-in"><Governance governance={governance} onChange={load} /></div>}
          {tab === "results" && <div className="tab-fade-in"><Results issues={issues} runAll={runAll} busy={busy} /></div>}
        </div>
      </div>
    </div>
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
      <div className="dashboard-layout">
        <div className="dashboard-sidebar">
          <div className="panel">
            <h2>Last run</h2>
            <p>{report?.generated_at || "No validation run yet."}</p>
          </div>
          <div className="panel">
            <h2>Latest rule created</h2>
            <p>{latestRule ? `${latestRule.rule_name} (${latestRule.created_by}, ${latestRule.created_at})` : "No rule history yet."}</p>
          </div>
        </div>
        <div className="dashboard-main">
          <div className="panel" style={{ height: "100%" }}>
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
  const [approveMsg, setApproveMsg] = useState("");
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(false);

  const scrollRef = useRef(null);

  const scroll = (direction) => {
    if (scrollRef.current) {
      const offset = direction === "left" ? -240 : 240;
      scrollRef.current.scrollBy({ left: offset, behavior: "smooth" });
    }
  };

  const createRule = async () => {
    setBusy(true);
    setLocalError("");
    setApproveMsg("");
    setResult(null);
    try {
      const payload = await api("/generate-rule-from-text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rule_text: ruleText, author: author.trim() || "business_user" }),
      });
      setResult(payload);
      setSidebarOpen(true);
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
    setApproveMsg("");
    try {
      await api(`/rules/${result.rule_id}/activate`, { method: "POST" });
      setResult((prev) => ({ ...prev, status: "active" }));
      // Always reload rules/governance so UI reflects the activation.
      await onCreated();
      // Run all validations so the new rule appears in Results immediately.
      try {
        await api("/run-all", { method: "POST" });
        setApproveMsg("Rule activated and results updated — check the Results tab.");
      } catch {
        setApproveMsg("Rule activated. Run validation manually to see results.");
      }
    } catch (e) {
      setLocalError(e.message);
    } finally {
      setApproving(false);
    }
  };

  const previewRows = result?.preview_rows || [];
  const previewColumns = previewRows.length ? Object.keys(previewRows[0]) : [];

  return (
    <section className={`createRuleContainer ${sidebarOpen ? "sidebar-open" : ""}`}>
      <div className={`createRuleMain ${sidebarOpen ? "shrunk" : ""}`}>
        <div className="panel createPanel">

        <div className="createPanelHeader">
          <h2>Create validation rule</h2>
          <p className="createPanelSub">Describe a data quality check in plain English — the AI writes and saves the SQL.</p>
        </div>

        {/* Section 1: Template and examples helper */}
        <div className="createFormSection">
          <div className="suggestHeaderRow">
            <h3 className="formSectionTitle">Start with a template or example</h3>
            <div className="sliderControls">
              <button type="button" className="sliderArrowBtn" onClick={() => scroll("left")} aria-label="Scroll templates left">
                <ChevronLeft size={16} />
              </button>
              <button type="button" className="sliderArrowBtn" onClick={() => scroll("right")} aria-label="Scroll templates right">
                <ChevronRight size={16} />
              </button>
            </div>
          </div>
          
          <div className="suggestScroll" ref={scrollRef}>
            {SUGGESTED_RULES.map((rule) => (
              <button key={rule.id} type="button" className="suggestCard" onClick={() => setRuleText(rule.rule_text)}>
                <span className="suggestBadge" style={{ background: rule.categoryColor }}>{rule.category}</span>
                <strong className="suggestName">{rule.name}</strong>
                <span className="suggestDesc">{rule.description}</span>
              </button>
            ))}
          </div>

          <label className="fieldLabel" htmlFor="sampleDropdown" style={{ marginTop: 14 }}>Or select from 25 common checks</label>
          <select id="sampleDropdown" defaultValue=""
            onChange={(e) => { if (e.target.value) setRuleText(e.target.value); e.target.value = ""; }}>
            <option value="" disabled>— select to pre-fill —</option>
            {SAMPLE_RULES_DROPDOWN.map((s, i) => <option key={i} value={s.text}>{s.label}</option>)}
          </select>
        </div>

        {/* Section 2: Main custom validation input */}
        <div className="createFormSection promptFormSection">
          <div className="fieldHeaderRow">
            <label className="fieldLabel" htmlFor="ruleText">Your validation check</label>
            {ruleText.trim() && (
              <button type="button" className="clearPromptBtn" onClick={() => setRuleText("")} title="Clear prompt text">
                Clear text
              </button>
            )}
          </div>
          <textarea id="ruleText" value={ruleText} rows={5}
            placeholder="e.g. Flag routing operations where all standard times are zero and it is not a final inspection"
            onChange={(e) => setRuleText(e.target.value)} />
        </div>

        <button type="button" className="createAdvancedBtn" onClick={() => setShowAdvanced(v => !v)}>
          <span className="advancedIcon">{showAdvanced ? "▾" : "▸"}</span> Advanced settings
        </button>
        {showAdvanced && (
          <div className="advancedFields">
            <label className="fieldLabel" htmlFor="ruleAuthor">Author / team</label>
            <input id="ruleAuthor" type="text" value={author} placeholder="your name or team"
              onChange={(e) => setAuthor(e.target.value)} />
          </div>
        )}

        <div className="formActions">
          <button className="primary" onClick={createRule} disabled={busy || !ruleText.trim()}>
            <Sparkles size={14} /> {busy ? "Generating…" : "Generate Rule"}
          </button>
          {result?.status === "draft" && (
            <button className="btn-approve" onClick={approveRule} disabled={approving}>
              <ShieldCheck size={14} /> {approving ? "Activating…" : "Approve & activate"}
            </button>
          )}
          {result?.status === "active" && (
            <span className="createStatusOk"><Check size={13} /> Active — running</span>
          )}
          {result && !sidebarOpen && (
            <button type="button" className="ghostBtn" onClick={() => setSidebarOpen(true)}>
              View Output →
            </button>
          )}
        </div>

        <p className="fieldHint">Rules save as <strong>drafts</strong> first. Approving activates the rule and immediately re-runs all validations.</p>

        {approveMsg && (
          <div className="createSuccessBanner">
            <Check size={13} /><span>{approveMsg}</span>
          </div>
        )}
        {localError && <div className="error" style={{ marginTop: 12, width: "100%" }}>{localError}</div>}
      </div>
      </div>

      {result && !sidebarOpen && (
        <button
          type="button"
          className="sidebarOpenToggle"
          onClick={() => setSidebarOpen(true)}
          title="Open Output Sidebar"
        >
          <Sparkles size={14} />
          <span>View Output ➔</span>
        </button>
      )}

      {result && (
        <aside className={`createRuleSidebar ${sidebarOpen ? "open" : ""}`}>
          <div className="sidebarHeader">
            <h3><Sparkles size={16} color="var(--color-flame)" /> Output</h3>
            <button type="button" className="closeBtn" onClick={() => setSidebarOpen(false)} aria-label="Close output sidebar">×</button>
          </div>
          <div className="sidebarContentScroll">
            <div className="panel">
              <div className="createResultTop">
              <div>
                <div className="createResultMeta">
                  <span className={`badge ${result.severity}`}>{result.severity}</span>
                  <span className="badge draft">{result.status}</span>
                </div>
                <h2 className="createResultName">{result.name}</h2>
              </div>
              <button type="button" className="ghostBtn"
                onClick={() => downloadFile(`${result.rule_id || "rule"}.json`, JSON.stringify(result, null, 2), "application/json")}>
                <Download size={13} /> Export
              </button>
            </div>
            {result.description && <p className="createResultDesc">{result.description}</p>}
            
            {result.business_impact && (
              <div className="businessImpactBox">
                <span className="impactBadgeLabel">Business Impact</span>
                <p className="createResultDesc">{result.business_impact}</p>
              </div>
            )}
            
            {result.source_fields?.length > 0 && (
              <div className="sourcePills">
                {result.source_fields.map(f => <span className="techTag" key={f}>{f}</span>)}
              </div>
            )}
          </div>

          <div className="panel">
            <div className="sectionHeader">
              <h2>Generated SQL</h2>
              <CopyButton text={result.sql.trim()} label="Copy" />
            </div>
            <HighlightedSql sql={result.sql.trim()} />
          </div>

          <div className="panel">
            <h2>Quality check</h2>
            {result.quality_warnings.length === 0 ? (
              <div className="createQualityClean"><Check size={14} /> No warnings — rule looks clean.</div>
            ) : (
              <div className="warningList">
                {result.quality_warnings.map((w, i) => (
                  <div className="warningRow" key={`${w.type}-${i}`}>
                    <span className="badge warning">{formatWarningType(w.type)}</span>
                    <div className="warning-rules">
                      {(w.rule_ids || []).map(id => <code className="warning-rule-chip" key={id}>{id}</code>)}
                    </div>
                    <span>{w.message}</span>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="panel preview-panel">
            <div className="sectionHeader">
              <h2>Preview <span className="createPreviewCount">{previewRows.length} row{previewRows.length !== 1 ? "s" : ""}</span></h2>
            </div>
            <div className="tableWrap">
              <table>
                <thead><tr>{previewColumns.map(c => <th key={c}>{c}</th>)}</tr></thead>
                <tbody>
                  {previewRows.map((row, i) => (
                    <tr key={i}>{previewColumns.map(c => <td key={c}>{String(row[c] ?? "")}</td>)}</tr>
                  ))}
                  {!previewRows.length && (
                    <tr><td className="empty" colSpan={Math.max(previewColumns.length, 1)}>No matching rows in the uploaded data.</td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
          </div>
        </aside>
      )}
    </section>
  );
}

function ResultTable({ columns, rows }) {
  return (
    <div className="miniTableWrap">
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

function HighlightedSql({ sql }) {
  if (!sql) return null;
  
  const keywords = [
    "SELECT", "FROM", "WHERE", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "ON",
    "AND", "OR", "AS", "GROUP BY", "ORDER BY", "HAVING", "LIMIT", "INSERT", 
    "UPDATE", "DELETE", "CREATE", "TABLE", "DROP", "ALTER", "WITH", "UNION",
    "ALL", "CASE", "WHEN", "THEN", "ELSE", "END", "IN", "IS NULL", "IS NOT NULL",
    "NOT", "LIKE", "EXISTS", "FLAG", "FIND"
  ];
  
  const functions = [
    "COUNT", "SUM", "AVG", "MIN", "MAX", "COALESCE", "IFNULL", "CONCAT", 
    "SUBSTR", "TRIM", "LOWER", "UPPER", "CAST", "ROUND", "DATE", "NOW"
  ];

  const regex = /(--.*|\/\*[\s\S]*?\*\/|'[^']*'|"[^"]*"|\b\d+\b|[a-zA-Z_][a-zA-Z0-9_]*|[^\s\w]+|\s+)/g;
  const tokens = sql.match(regex) || [sql];

  return (
    <pre className="sql-editor-view">
      <code>
        {tokens.map((token, i) => {
          const upper = token.toUpperCase();
          if (token.startsWith('--') || token.startsWith('/*')) {
            return <span key={i} className="sql-comment">{token}</span>;
          }
          if ((token.startsWith("'") && token.endsWith("'")) || (token.startsWith('"') && token.endsWith('"'))) {
            return <span key={i} className="sql-string">{token}</span>;
          }
          if (/^\d+$/.test(token)) {
            return <span key={i} className="sql-number">{token}</span>;
          }
          if (keywords.includes(upper)) {
            return <span key={i} className="sql-keyword">{token}</span>;
          }
          if (functions.includes(upper)) {
            return <span key={i} className="sql-function">{token}</span>;
          }
          return token;
        })}
      </code>
    </pre>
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
  const [showDetail, setShowDetail] = React.useState(true);
  const rowCount = message.rowCount ?? rows.length;
  return (
    <div className={`msg ${isUser ? "user" : "bot"}`}>
      <div className={`avatar ${isUser ? "user" : "bot"}`}>
        {isUser ? <User size={16} /> : <Bot size={16} />}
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

        {/* Single always-visible footer strip for all post-answer actions */}
        {hasData && !streaming && (
          <div className="msgFooter">
            <CopyButton text={message.text} label="Copy" />
            {columns.length > 0 && (
              <>
                <button
                  type="button"
                  className="msgAction"
                  onClick={() => downloadFile(`ask-result-${stamp}.csv`, toCsv(columns, rows), "text/csv")}
                >
                  <Download size={13} /> CSV
                </button>
                <button
                  type="button"
                  className="msgAction"
                  onClick={() =>
                    downloadFile(
                      `ask-result-${stamp}.json`,
                      JSON.stringify({ question: message.question, sql: message.sql, answer: message.text, columns, rows }, null, 2),
                      "application/json",
                    )
                  }
                >
                  <FileJson size={13} /> JSON
                </button>
                <span className="msgFooter-sep" />
                <button
                  type="button"
                  className={`msgAction${showDetail ? " msgAction--active" : ""}`}
                  onClick={() => setShowDetail((v) => !v)}
                >
                  <Database size={13} /> {rowCount} row{rowCount !== 1 ? "s" : ""} {showDetail ? "▾" : "▸"}
                </button>
              </>
            )}
            {!columns.length && (
              <>
                <span className="msgFooter-sep" />
                <button
                  type="button"
                  className={`msgAction${showDetail ? " msgAction--active" : ""}`}
                  onClick={() => setShowDetail((v) => !v)}
                >
                  <Database size={13} /> SQL {showDetail ? "▾" : "▸"}
                </button>
              </>
            )}
          </div>
        )}

        {/* Expandable SQL + data table, toggled by the footer button */}
        {hasData && showDetail && (
          <div className="msgDetail">
            <div className="sqlBlock">
              <HighlightedSql sql={message.sql} />
              <div className="sqlBlockActions"><CopyButton text={message.sql} label="Copy SQL" /></div>
            </div>
            {columns.length > 0 && <ResultTable columns={columns} rows={rows} />}
          </div>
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
  const [listening, setListening] = useState(false);
  const threadRef = useRef(null);
  const inputRef = useRef(null);
  const recognitionRef = useRef(null);

  const SpeechRecognition = typeof window !== "undefined"
    ? (window.SpeechRecognition || window.webkitSpeechRecognition)
    : null;

  const toggleVoice = () => {
    if (!SpeechRecognition) return;

    if (listening) {
      recognitionRef.current?.stop();
      return;
    }

    const rec = new SpeechRecognition();
    rec.continuous = false;
    rec.interimResults = true;
    rec.lang = navigator.language || "en-US";

    const baseText = question;
    let accumulated = "";
    let lastInterim = "";

    rec.onstart = () => setListening(true);

    rec.onresult = (e) => {
      let finalPart = "";
      let interimPart = "";
      for (let i = 0; i < e.results.length; i++) {
        if (e.results[i].isFinal) {
          finalPart += e.results[i][0].transcript;
        } else {
          interimPart += e.results[i][0].transcript;
        }
      }
      accumulated = finalPart;
      lastInterim = interimPart;
      const next = (baseText ? baseText + " " : "") + accumulated + interimPart;
      setQuestion(next.trimStart());
      if (inputRef.current) autoGrow(inputRef.current);
    };

    rec.onend = () => {
      setListening(false);
      recognitionRef.current = null;
      if (inputRef.current) inputRef.current.focus();
    };

    rec.onerror = () => {
      setListening(false);
      recognitionRef.current = null;
    };

    recognitionRef.current = rec;
    rec.start();
  };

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
        <button type="button" className="btn-ghost-sm" onClick={newChat} disabled={busy || empty}>
          <Plus size={14} /> New chat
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
            <p>Plain English in, a clear answer out. The model writes a read-only query, it is safety-checked and run on your data, then explains the result. Ask follow-ups to refine (e.g. “only critical”, “group by material”) and download any result as CSV or JSON.</p>
            {!llm?.available && (
              <div className="error">Needs an OpenRouter API key — get a free one at <code>openrouter.ai/keys</code> and set <code>OPENROUTER_API_KEY</code> in your <code>.env</code>.</div>
            )}
            <div className="exampleChips">
              {ASK_EXAMPLES.map((text) => (
                <button key={text} type="button" className="exampleChip" onClick={() => send(text)} disabled={busy || !llm?.available}>{text}</button>
              ))}
            </div>
          </div>
        ) : (
          messages.map((message) => <ChatMessage key={message.id} message={message} />)
        )}
      </div>
      <div className="askComposer">
        {listening && (
          <div className="listeningOverlay">
            <span className="pulseCircle"></span>
            Listening... speak now
          </div>
        )}
        <textarea
          ref={inputRef}
          value={question}
          onChange={(e) => { setQuestion(e.target.value); autoGrow(e.target); }}
          onKeyDown={onKeyDown}
          rows={1}
          disabled={!llm?.available}
          placeholder={llm?.available ? "Ask a question…  (Enter to send, Shift+Enter for a new line)" : "Set OPENROUTER_API_KEY to start asking…"}
        />
        {SpeechRecognition && (
          <button
            type="button"
            className={`micBtn${listening ? " micBtn--on" : ""}`}
            onClick={toggleVoice}
            title={listening ? "Stop recording" : "Voice input"}
            aria-label={listening ? "Stop recording" : "Voice input"}
            disabled={!llm?.available}
          >
            {/* Show Mic always — red pulsing color signals active recording.
                MicOff as an icon is confusing: it looks like mic is disabled, not that clicking stops it. */}
            {listening ? <Mic size={16} /> : <Mic size={16} />}
          </button>
        )}
        <button
          className="primary send-btn"
          onClick={() => send()}
          disabled={busy || !question.trim() || !llm?.available}
          aria-label={busy ? "Thinking…" : "Send"}
          title={busy ? "Thinking…" : "Send"}
        >
          <Send size={16} />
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
    <section className="governanceGrid">
      <div className="panel">
        <h2>Quality warnings</h2>
        <div className="warningList">
          {warnings.map((warning, index) => (
            <div className="warningRow" key={`${warning.type}-${index}`}>
              <span className="badge warning" title={formatWarningType(warning.type)}>{formatWarningType(warning.type)}</span>
              <div className="warning-rules">
                {(warning.rule_ids || []).map((id) => (
                  <code className="warning-rule-chip" key={id}>{id}</code>
                ))}
              </div>
              <span>{warning.message}</span>
            </div>
          ))}
          {!warnings.length && (
            <div className="createQualityClean"><Check size={14} /> No duplicate, overlap, or contradiction warnings.</div>
          )}
        </div>
      </div>
      <div className="panel">
        <h2>Rule history</h2>
        {actionError && <div className="error">{actionError}</div>}
        <div className="tableWrap">
          <table className="table-governance">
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
                  <td>
                    <div className="tag-container">
                      {(rule.source_fields || []).map((field) => (
                        <span className="table-tag field-tag" key={field}>{field}</span>
                      ))}
                      {!(rule.source_fields || []).length && <span className="muted">—</span>}
                    </div>
                  </td>
                  <td>
                    <div className="tag-container">
                      {(rule.quality_warnings || []).map((w, idx) => (
                        <span className={`table-tag warning-tag ${w.type}`} key={idx}>{w.type}</span>
                      ))}
                      {!(rule.quality_warnings || []).length && <span className="muted">—</span>}
                    </div>
                  </td>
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
          <HighlightedSql sql={rule.sql.trim()} />
        </div>
      ))}
    </section>
  );
}

function Results({ issues, runAll, busy }) {
  const exportCsv = async () => {
    try {
      const res = await fetch(`${API}/report/export`, { headers: authHeaders() });
      const text = await res.text();
      downloadFile("routing_guard_report.csv", text, "text/csv");
    } catch (e) {
      alert("CSV export failed: " + e.message);
    }
  };
  const exportJson = () => {
    downloadFile("routing_guard_issues.json", JSON.stringify(issues, null, 2), "application/json");
  };

  return (
    <section className="results-section">
      <div className="sectionHeader">
        <h2>Validation issues <span className="countPill">{issues.length}</span></h2>
        {issues.length > 0 && (
          <div className="ruleHeader">
            <button onClick={exportCsv}>
              <Download size={16} /> Export CSV
            </button>
            <button onClick={exportJson}>
              <FileJson size={16} /> Export JSON
            </button>
          </div>
        )}
      </div>

      {issues.length > 0 ? (
        <div className="tableWrap">
          <table className="table-results">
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
            </tbody>
          </table>
        </div>
      ) : (
        <div className="panel empty-state-panel">
          <div className="empty-state-icon">
            <ShieldCheck size={48} color="var(--color-success)" />
          </div>
          <h3>Your SAP Data is Clean</h3>
          <p>No master-data issues or routing violations were detected in the active dataset. All records match the active business rules perfectly.</p>
          
          <div className="empty-state-checks">
            <div className="check-item"><Check size={14} /> <span>All active BOM components verified</span></div>
            <div className="check-item"><Check size={14} /> <span>All routing group operations checked</span></div>
            <div className="check-item"><Check size={14} /> <span>Deterministic and NLP rules applied</span></div>
          </div>

          <div className="empty-state-actions">
            <button className="primary" onClick={runAll} disabled={busy}>
              <RefreshCw size={14} className={busy ? "spinIcon" : ""} /> {busy ? "Running Checks..." : "Re-run Validation"}
            </button>
          </div>
        </div>
      )}
    </section>
  );
}


class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, error: null };
  }
  static getDerivedStateFromError(error) {
    return { hasError: true, error };
  }
  render() {
    if (this.state.hasError) {
      return (
        <div style={{ padding: "2rem", textAlign: "center", color: "#dc2626" }}>
          <h2>Something went wrong</h2>
          <p style={{ color: "#64748b", marginTop: "0.5rem" }}>{this.state.error?.message}</p>
          <button
            onClick={() => this.setState({ hasError: false, error: null })}
            style={{ marginTop: "1rem", padding: "0.5rem 1rem", background: "#2563eb", color: "#fff", border: "none", borderRadius: "6px", cursor: "pointer" }}
          >
            Try Again
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

createRoot(document.getElementById("root")).render(<ErrorBoundary><App /></ErrorBoundary>);
