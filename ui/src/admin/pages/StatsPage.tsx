import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatedNumber, EdButton } from "../components/EditorialPrimitives";
import { apiReq } from "../lib/api";
import { useApp } from "../lib/context";
import {
  errorMessage,
  type ClearHistoryResponse,
  type StatisticsDayRecord,
  type StatisticsResponse,
  type StatisticsSummary,
  type TopSong,
} from "../lib/types";

const DAY_WINDOWS = [7, 14, 30] as const;

export function StatsPage() {
  const { setStatus, toast, confirm } = useApp();
  const [days, setDays] = useState<number>(7);
  const [songs, setSongs] = useState<TopSong[]>([]);
  const [recentSongs, setRecentSongs] = useState<TopSong[]>([]);
  const [recentDays, setRecentDays] = useState<StatisticsDayRecord[]>([]);
  const [todayPlays, setTodayPlays] = useState(0);
  const [summary, setSummary] = useState<StatisticsSummary>({});
  const [page, setPage] = useState(1);
  const [pages, setPages] = useState(1);
  const [total, setTotal] = useState(0);
  const [leaderCount, setLeaderCount] = useState(0);
  const [loading, setLoading] = useState(true);
  const loadSeqRef = useRef(0);

  const loadTop = useCallback(async (targetPage = page, targetDays = days) => {
    const seq = ++loadSeqRef.current;
    try {
      const data = await apiReq<StatisticsResponse>(
        `/admin/api/statistics?days=${targetDays}&top_page=${targetPage}&top_page_size=12`
      );
      if (seq !== loadSeqRef.current) return;
      const nextSongs = data.top_songs || [];
      setSongs(nextSongs);
      setRecentSongs(data.recent_songs || []);
      setRecentDays(data.recent_days || []);
      setTodayPlays(Number(data.today?.total_plays || 0));
      setSummary(data.summary || {});
      setPage(data.top_page || 1);
      setPages(data.top_pages || 1);
      setTotal(data.top_total || 0);
      setLeaderCount(
        data.top_leader_plays != null
          ? Number(data.top_leader_plays || 0)
          : nextSongs.length
            ? Number(nextSongs[0].play_count || 0)
            : 0
      );
      setLoading(false);
      setStatus("统计已同步", "success");
    } catch (e: unknown) {
      if (seq !== loadSeqRef.current) return;
      setLoading(false);
      setStatus("加载失败", "error");
      toast(errorMessage(e, "加载统计失败"), "error");
    }
  }, [days, page, setStatus, toast]);

  useEffect(() => {
    void loadTop(1, days);
    return () => {
      loadSeqRef.current += 1;
    };
  }, []);

  const orderedDays = useMemo(() => [...recentDays].reverse(), [recentDays]);
  const maxDayPlays = useMemo(
    () => orderedDays.reduce((acc, d) => Math.max(acc, Number(d.total_plays || 0)), 1),
    [orderedDays]
  );

  const clearHistory = async () => {
    const ok = await confirm("清空播放历史", "确认永久删除全部播放历史记录？此操作不可撤销。", { okText: "确认清空" });
    if (!ok) return;
    try {
      const res = await apiReq<ClearHistoryResponse>("/admin/api/statistics/clear_history", { method: "POST", body: "{}" });
      loadSeqRef.current += 1;
      toast(`已清理 ${res.deleted || 0} 条记录`, "warning");
      await loadTop(1, days);
    } catch (e: unknown) {
      toast(errorMessage(e, "清理失败"), "error");
    }
  };

  return (
    <div className="ed-chapter">
      <div className="ed-chapter-bar">
        <div className="ed-chapter-bar__left">
          <h2 className="ed-chapter-bar__title">统计</h2>
        </div>
        <div className="ed-chapter-bar__actions">
          {DAY_WINDOWS.map((d) => (
            <EdButton
              key={d}
              size="sm"
              variant={days === d ? "primary" : "ghost"}
              onClick={() => {
                setDays(d);
                void loadTop(1, d);
              }}
            >
              近 {d} 天
            </EdButton>
          ))}
          <EdButton size="sm" variant="ghost" onClick={() => loadTop(page, days)}>刷新</EdButton>
          <EdButton size="sm" variant="danger" onClick={clearHistory}>清空历史</EdButton>
        </div>
      </div>

      <div className="ed-grid ed-grid--4">
        <div className="ed-cell">
          <div className="ed-label"><span>今日播放</span></div>
          <div className="ed-num-lg"><AnimatedNumber value={todayPlays} /></div>
        </div>
        <div className="ed-cell">
          <div className="ed-label"><span>累计播放</span></div>
          <div className="ed-num-lg"><AnimatedNumber value={Number(summary.total_plays || 0)} /></div>
        </div>
        <div className="ed-cell">
          <div className="ed-label"><span>上榜歌曲</span></div>
          <div className="ed-num-lg"><AnimatedNumber value={total} /></div>
        </div>
        <div className="ed-cell">
          <div className="ed-label"><span>榜首播放</span></div>
          <div className="ed-num-lg"><AnimatedNumber value={leaderCount} /></div>
        </div>
      </div>

      <div className="ed-grid ed-grid--2">
        <section className="ed-cell">
          <div className="ed-label" style={{ marginBottom: 14 }}>
            <span>近 {days} 天每日播放</span>
          </div>
          {loading ? (
            <div style={{ display: "grid", gap: 10 }}>
              {Array.from({ length: 5 }).map((_, idx) => (
                <div key={`day-skel-${idx}`} className="ed-skel" style={{ height: 14, width: `${92 - idx * 8}%` }} />
              ))}
            </div>
          ) : orderedDays.length === 0 ? (
            <div className="ed-empty" style={{ padding: "24px 0" }}>暂无每日趋势数据</div>
          ) : (
            <div style={{ display: "grid", gap: 8 }}>
              {orderedDays.map((day) => {
                const count = Number(day.total_plays || 0);
                const pct = Math.max(4, Math.round((count / maxDayPlays) * 100));
                return (
                  <div
                    key={day.date}
                    style={{
                      display: "grid",
                      gridTemplateColumns: "92px minmax(0, 1fr) 44px",
                      alignItems: "center",
                      gap: 10,
                      fontSize: 12,
                    }}
                  >
                    <span style={{ fontFamily: "var(--font-mono)", color: "var(--ink-faint)" }}>
                      {day.date.slice(5)}
                    </span>
                    <div
                      style={{
                        height: 8,
                        borderRadius: 999,
                        background: "rgba(255, 255, 255, 0.08)",
                        overflow: "hidden",
                      }}
                    >
                      <div
                        style={{
                          width: `${count > 0 ? pct : 0}%`,
                          height: "100%",
                          borderRadius: 999,
                          background: "var(--accent)",
                        }}
                      />
                    </div>
                    <span style={{ fontFamily: "var(--font-mono)", textAlign: "right", color: "var(--ink)" }}>
                      {count}
                    </span>
                  </div>
                );
              })}
            </div>
          )}
        </section>

        <section className="ed-cell ed-cell--flush">
          <div style={{ padding: "18px 22px 12px" }}>
            <div className="ed-label"><span>最近播放</span></div>
          </div>
          <div className="ed-table-wrap">
            <table className="ed-table">
              <thead>
                <tr>
                  <th style={{ width: "44%" }}>歌曲</th>
                  <th style={{ width: "28%" }}>歌手</th>
                  <th style={{ width: "28%" }}>播放时间</th>
                </tr>
              </thead>
              <tbody>
                {loading ? (
                  Array.from({ length: 4 }).map((_, idx) => (
                    <tr key={`recent-skel-${idx}`}>
                      <td><span className="ed-skel" style={{ display: "block", width: "75%", height: 14 }} /></td>
                      <td><span className="ed-skel" style={{ display: "block", width: "60%", height: 14 }} /></td>
                      <td><span className="ed-skel" style={{ display: "block", width: "80%", height: 14 }} /></td>
                    </tr>
                  ))
                ) : recentSongs.length === 0 ? (
                  <tr><td colSpan={3} className="ed-empty">暂无最近播放</td></tr>
                ) : (
                  recentSongs.map((item, idx) => (
                    <tr key={`${item.song_name}-${item.last_played_at}-${idx}`}>
                      <td style={{ color: "var(--ink)", fontWeight: 500 }}>{item.song_name || "-"}</td>
                      <td>{item.artist || "-"}</td>
                      <td style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>{item.last_played_at || "-"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </section>
      </div>

      <section className="ed-cell ed-cell--flush" style={{ flex: 1 }}>
        <div className="ed-table-wrap">
          <table className="ed-table">
            <thead>
              <tr>
                <th style={{ width: "8%" }}>NO.</th>
                <th style={{ width: "36%" }}>歌曲</th>
                <th style={{ width: "24%" }}>歌手</th>
                <th style={{ width: "12%" }}>次数</th>
                <th style={{ width: "20%" }}>最后播放</th>
              </tr>
            </thead>
            <tbody>
              {loading ? (
                Array.from({ length: 5 }).map((_, idx) => (
                  <tr key={`top-skel-${idx}`}>
                    <td><span className="ed-skel" style={{ display: "block", width: 24, height: 14 }} /></td>
                    <td><span className="ed-skel" style={{ display: "block", width: "70%", height: 14 }} /></td>
                    <td><span className="ed-skel" style={{ display: "block", width: "55%", height: 14 }} /></td>
                    <td><span className="ed-skel" style={{ display: "block", width: 32, height: 14 }} /></td>
                    <td><span className="ed-skel" style={{ display: "block", width: "75%", height: 14 }} /></td>
                  </tr>
                ))
              ) : songs.length === 0 ? (
                <tr><td colSpan={5} className="ed-empty">暂无统计数据</td></tr>
              ) : (
                songs.map((item, i) => {
                  const rank = (page - 1) * 12 + i + 1;
                  return (
                    <tr key={`${item.song_name}-${i}`}>
                      <td>
                        <span className={`ed-rank-num${rank <= 3 ? " ed-rank-num--top" : ""}`}>
                          {String(rank).padStart(2, "0")}
                        </span>
                      </td>
                      <td style={{ color: "var(--ink)", fontWeight: 500 }}>{item.song_name || "-"}</td>
                      <td>{item.artist || "-"}</td>
                      <td style={{ fontFamily: "var(--font-mono)", color: "var(--ink)" }}>{item.play_count || 0}</td>
                      <td style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>{item.last_played_at || "-"}</td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        <div
          style={{
            padding: "14px 24px",
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
          }}
        >
          <div style={{ display: "flex", gap: 6 }}>
            <EdButton size="sm" variant="ghost" disabled={page <= 1} onClick={() => loadTop(page - 1, days)}>上一页</EdButton>
            <EdButton size="sm" variant="ghost" disabled={page >= pages} onClick={() => loadTop(page + 1, days)}>下一页</EdButton>
          </div>
          <span style={{ fontFamily: "var(--font-mono)", fontSize: 11, color: "var(--ink-faint)" }}>
            第 {page} / {pages} 页 · 共 {total} 首
          </span>
        </div>
      </section>
    </div>
  );
}
