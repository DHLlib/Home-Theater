import { useEffect, useMemo, useState } from "react";
import {
  getIngestFilter,
  purgeIngestFilter,
  setIngestFilter,
} from "../api/settings";
import { toastError, toastSuccess } from "../utils/toast";

function FilterIcon({ size = 18 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M22 3H2l8 9.46V19l4 2v-8.54z" />
    </svg>
  );
}

function CheckIcon({ size = 14 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <polyline points="20 6 9 17 4 12" />
    </svg>
  );
}

const cardBase: React.CSSProperties = {
  position: "relative",
  background:
    "linear-gradient(145deg, var(--tint-soft) 0%, var(--tint-softer) 100%)",
  border: "1px solid var(--glass-border)",
  borderRadius: 18,
  padding: "22px 24px",
};

const inputBase: React.CSSProperties = {
  padding: "10px 14px",
  borderRadius: 10,
  border: "1px solid var(--glass-border-bright)",
  background: "rgba(0,0,0,0.35)",
  color: "var(--text-primary)",
  fontSize: 14,
  fontFamily: "inherit",
  outline: "none",
};

const labelStyle: React.CSSProperties = {
  fontSize: 12,
  fontWeight: 600,
  letterSpacing: "0.08em",
  textTransform: "uppercase",
  color: "var(--primary)",
};

const titleStyle: React.CSSProperties = {
  margin: 0,
  fontSize: 16,
  fontWeight: 600,
  color: "var(--text-primary)",
  letterSpacing: 0.3,
};

const descStyle: React.CSSProperties = {
  fontSize: 13,
  color: "var(--text-secondary)",
  lineHeight: 1.5,
};

const chipStyle: React.CSSProperties = {
  display: "inline-flex",
  alignItems: "center",
  gap: 6,
  padding: "5px 10px",
  borderRadius: 20,
  fontSize: 12,
  background: "rgba(74,222,128,0.10)",
  color: "var(--primary)",
  border: "1px solid rgba(74,222,128,0.18)",
};

function sameList(a: string[], b: string[]) {
  return a.length === b.length && a.every((item, idx) => item === b[idx]);
}

export default function IngestFilterSettings() {
  const [enabled, setEnabled] = useState(false);
  const [savedEnabled, setSavedEnabled] = useState(false);
  const [keywords, setKeywords] = useState<string[]>([]);
  const [savedKeywords, setSavedKeywords] = useState<string[]>([]);
  const [matchTypeName, setMatchTypeName] = useState(true);
  const [savedMatchTypeName, setSavedMatchTypeName] = useState(true);
  const [defaults, setDefaults] = useState<string[]>([]);
  const [maxKeywords, setMaxKeywords] = useState(30);
  const [draft, setDraft] = useState("");
  const [saving, setSaving] = useState(false);
  const [purging, setPurging] = useState(false);
  const [lastPurge, setLastPurge] = useState<{ deleted: number; truncated: boolean } | null>(
    null
  );

  useEffect(() => {
    getIngestFilter()
      .then((data) => {
        setEnabled(data.enabled);
        setSavedEnabled(data.enabled);
        setKeywords(data.keywords);
        setSavedKeywords(data.keywords);
        setMatchTypeName(data.match_type_name);
        setSavedMatchTypeName(data.match_type_name);
        setDefaults(data.defaults);
        setMaxKeywords(data.max_keywords);
      })
      .catch(() => toastError("读取采集过滤规则失败"));
  }, []);

  const keywordDirty = !sameList(keywords, savedKeywords);
  const dirty =
    enabled !== savedEnabled || matchTypeName !== savedMatchTypeName || keywordDirty;

  const canPurge = useMemo(
    () => savedEnabled && savedKeywords.length > 0 && !purging,
    [savedEnabled, savedKeywords, purging]
  );

  const addKeyword = (raw: string) => {
    const word = raw.trim();
    if (!word) return;
    if (keywords.includes(word)) {
      setDraft("");
      return;
    }
    if (keywords.length >= maxKeywords) {
      toastError(`最多 ${maxKeywords} 个关键词`);
      return;
    }
    setKeywords([...keywords, word]);
    setDraft("");
  };

  const removeKeyword = (word: string) => {
    setKeywords(keywords.filter((item) => item !== word));
  };

  const save = async () => {
    if (enabled && keywords.length === 0) {
      toastError("启用前请至少添加一个关键词");
      return;
    }
    setSaving(true);
    try {
      const data = await setIngestFilter({
        enabled,
        keywords,
        match_type_name: matchTypeName,
      });
      setEnabled(data.enabled);
      setSavedEnabled(data.enabled);
      setKeywords(data.keywords);
      setSavedKeywords(data.keywords);
      setMatchTypeName(data.match_type_name);
      setSavedMatchTypeName(data.match_type_name);
      toastSuccess(data.enabled ? "采集过滤已开启" : "采集过滤已关闭");
    } catch (e: any) {
      toastError(e?.message || "保存采集过滤规则失败");
    } finally {
      setSaving(false);
    }
  };

  const purge = async () => {
    setPurging(true);
    try {
      const data = await purgeIngestFilter();
      setLastPurge({ deleted: data.deleted, truncated: data.truncated });
      if (data.deleted === 0) {
        toastSuccess("没有需要清理的条目");
      } else {
        toastSuccess(
          data.truncated
            ? `已清理 ${data.deleted} 条，还有更多，可再次点击`
            : `已清理 ${data.deleted} 条`
        );
      }
    } catch (e: any) {
      toastError(e?.message || "清理失败");
    } finally {
      setPurging(false);
    }
  };

  const suggestions = defaults.filter((word) => !keywords.includes(word));

  return (
    <section style={{ display: "flex", flexDirection: "column", gap: 18 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 2 }}>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            width: 38,
            height: 38,
            borderRadius: 12,
            background:
              "linear-gradient(135deg, rgba(74,222,128,0.18), rgba(74,222,128,0.05))",
            color: "var(--primary)",
            border: "1px solid rgba(74,222,128,0.22)",
          }}
        >
          <FilterIcon size={18} />
        </div>
        <div>
          <h2 style={{ ...titleStyle, fontSize: 18 }}>采集过滤</h2>
          <p style={{ margin: "2px 0 0", fontSize: 12, color: "var(--text-muted)" }}>
            命中的条目在采集入库前直接丢弃，不再出现在列表与聚合里
          </p>
        </div>
      </div>

      <div style={cardBase}>
        <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
          <div style={{ display: "flex", alignItems: "flex-start", gap: 12 }}>
            <div style={{ color: "var(--primary)", marginTop: 2 }}>
              <FilterIcon size={18} />
            </div>
            <div style={{ flex: 1 }}>
              <div style={labelStyle}>INGEST FILTER</div>
              <h3 style={{ ...titleStyle, marginTop: 4 }}>拦截关键词</h3>
              <p style={descStyle}>
                标题（或分类名）包含任一关键词的条目，采集时直接跳过，不写入缓存。
                解说、预告这类内容一旦入库会和正片并成同一组，所以在采集阶段拦最干净。
              </p>
            </div>
          </div>

          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              flexWrap: "wrap",
            }}
          >
            <label
              style={{ display: "flex", alignItems: "center", gap: 12, cursor: "pointer" }}
            >
              <input
                type="checkbox"
                checked={enabled}
                onChange={(e) => setEnabled(e.target.checked)}
                style={{ position: "absolute", opacity: 0, width: 0, height: 0 }}
                aria-label="启用采集过滤"
              />
              <span
                style={{
                  position: "relative",
                  width: 48,
                  height: 26,
                  borderRadius: 13,
                  background: enabled ? "var(--primary)" : "var(--tint-line)",
                  border: `1px solid ${
                    enabled ? "var(--primary)" : "var(--glass-border-bright)"
                  }`,
                  boxShadow: enabled ? "0 0 12px var(--primary-glow)" : "none",
                  transition:
                    "background var(--dur-fast) var(--ease-standard), border-color var(--dur-fast) var(--ease-standard)",
                }}
              >
                <span
                  style={{
                    position: "absolute",
                    top: 2,
                    left: enabled ? 24 : 2,
                    width: 20,
                    height: 20,
                    borderRadius: "50%",
                    background: "#000",
                    transition: "left var(--dur-fast) var(--ease-standard)",
                  }}
                />
              </span>
              <span
                style={{
                  fontSize: 14,
                  color: enabled ? "var(--primary)" : "var(--text-secondary)",
                  fontWeight: 500,
                }}
              >
                {enabled ? "已启用" : "已关闭"}
              </span>
            </label>

            <label
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                fontSize: 13,
                color: "var(--text-secondary)",
                cursor: "pointer",
              }}
            >
              <input
                type="checkbox"
                checked={matchTypeName}
                onChange={(e) => setMatchTypeName(e.target.checked)}
                style={{ width: 16, height: 16, accentColor: "var(--primary)" }}
              />
              同时匹配分类名
            </label>
          </div>

          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
              <input
                type="text"
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addKeyword(draft);
                  }
                }}
                placeholder="输入关键词后回车或点添加，例如：影视解说"
                maxLength={20}
                style={{ ...inputBase, flex: 1, minWidth: 240 }}
                aria-label="新增拦截关键词"
              />
              <button
                className="btn"
                type="button"
                onClick={() => addKeyword(draft)}
                disabled={!draft.trim()}
                style={{
                  minHeight: 40,
                  padding: "0 18px",
                  borderRadius: 10,
                  opacity: draft.trim() ? 1 : 0.5,
                }}
              >
                添加
              </button>
            </div>

            <div style={{ display: "flex", gap: 8, flexWrap: "wrap", minHeight: 30 }}>
              {keywords.length === 0 && (
                <span style={{ fontSize: 13, color: "var(--text-muted)" }}>
                  还没有关键词。常用：
                  {suggestions.map((word) => (
                    <button
                      key={word}
                      type="button"
                      className="btn"
                      onClick={() => addKeyword(word)}
                      style={{
                        marginLeft: 8,
                        minHeight: 28,
                        padding: "0 10px",
                        borderRadius: 999,
                        fontSize: 12,
                      }}
                    >
                      + {word}
                    </button>
                  ))}
                </span>
              )}
              {keywords.map((word) => (
                <span
                  key={word}
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 6,
                    padding: "5px 8px 5px 12px",
                    borderRadius: 999,
                    fontSize: 13,
                    background: "var(--tint-soft)",
                    border: "1px solid var(--glass-border-bright)",
                    color: "var(--text-primary)",
                  }}
                >
                  {word}
                  <button
                    type="button"
                    onClick={() => removeKeyword(word)}
                    aria-label={`删除关键词 ${word}`}
                    style={{
                      width: 22,
                      height: 22,
                      borderRadius: "50%",
                      border: "none",
                      background: "transparent",
                      color: "var(--text-muted)",
                      cursor: "pointer",
                      fontSize: 15,
                      lineHeight: 1,
                    }}
                  >
                    ×
                  </button>
                </span>
              ))}
            </div>

            <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
              <button
                className="btn btn-primary"
                onClick={save}
                disabled={!dirty || saving}
                style={{
                  minHeight: 40,
                  padding: "0 20px",
                  borderRadius: 10,
                  opacity: dirty && !saving ? 1 : 0.5,
                }}
              >
                {saving ? "保存中…" : "保存规则"}
              </button>
              <span style={chipStyle}>
                <CheckIcon size={12} />
                <span>
                  当前配置：
                  {savedEnabled
                    ? `已启用（${savedKeywords.length} 个关键词${
                        savedMatchTypeName ? "，含分类名" : ""
                      }）`
                    : "已关闭"}
                </span>
              </span>
            </div>
          </div>
        </div>
      </div>

      <div style={cardBase}>
        <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
          <div>
            <div style={labelStyle}>BACKFILL CLEANUP</div>
            <h3 style={{ ...titleStyle, marginTop: 4 }}>清理已入库的条目</h3>
            <p style={descStyle}>
              规则只影响之后的采集。这里删除已经入库的匹配条目并刷新聚合，每次最多 5000 条，
              清理完提示还有剩余时可以再点一次。
            </p>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
            <button
              className="btn"
              onClick={purge}
              disabled={!canPurge}
              style={{
                minHeight: 40,
                padding: "0 18px",
                borderRadius: 10,
                opacity: canPurge ? 1 : 0.5,
              }}
            >
              {purging ? "清理中…" : "清理已入库条目"}
            </button>
            {!savedEnabled && (
              <span style={{ fontSize: 12, color: "var(--text-muted)" }}>
                先保存并启用规则后才能清理
              </span>
            )}
            {lastPurge && (
              <span style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                上次清理 {lastPurge.deleted} 条
                {lastPurge.truncated ? "（还有剩余）" : ""}
              </span>
            )}
          </div>
        </div>
      </div>
    </section>
  );
}
