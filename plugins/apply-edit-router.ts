// apply-edit-router.ts — 硬路由门禁：大编辑/连续未命中改派 apply_edit（Osmosis 转录）
// 与 apply-edit skill 并存：skill 教模型怎么用，插件把越界调用拦下改派（提示词→代码硬化）。
// 规则（v1，阈值随影子数据调整）：
//   ① edit 的 old/newString 任一侧 >APPLY_ROUTER_MAX_LINES（默认 40）行 → 阻断并指引 apply_edit
//   ② 同文件原生 edit 连续 ≥2 次未命中（输出含 not found 类）→ 阻断重试，指引 apply_edit
//   ③ 全部事件写 /tmp/opencode/apply-edit-router/log.jsonl（影子模式数据源）
// Kill switch: APPLY_ROUTER_OFF=1（setup 零注册）；调试: APPLY_ROUTER_DEBUG=1
// 生效：OpenCode 插件在进程启动时加载——安装/更新后须重启 service（config-restart-nudge）。
// fail-open：内部任何异常不拦截编辑（只拦本插件显式抛出的改派指令）。
import { appendFileSync, mkdirSync } from "node:fs";

export default {
  id: "apply-edit-router",
  setup(ctx) {
    if (process.env.APPLY_ROUTER_OFF === "1") return;
    const MAX_LINES = Number(process.env.APPLY_ROUTER_MAX_LINES || 40);
    const MAX_FAILS = 2;
    const DIR = "/tmp/opencode/apply-edit-router";
    const log = (obj) => {
      try {
        mkdirSync(DIR, { recursive: true });
        appendFileSync(`${DIR}/log.jsonl`, JSON.stringify({ t: new Date().toISOString(), ...obj }) + "\n");
      } catch { /* 日志 best-effort */ }
    };
    const lines = (s) => (typeof s === "string" && s ? s.split("\n").length : 0);
    const fails = new Map();
    const fileOf = (a) =>
      ["filePath", "file_path", "path"].map((k) => a?.[k]).find((v) => typeof v === "string" && v) || "";

    const before = async (event) => {
      try {
        if (String(event?.tool || "").toLowerCase() !== "edit") return;
        const a = event?.input ?? {};
        const file = fileOf(a);
        if (!file) return;
        const n = Math.max(lines(a.oldString ?? a.old_string), lines(a.newString ?? a.new_string));
        if (n > MAX_LINES) {
          log({ kind: "block-large", file, lines: n });
          throw new Error(
            `[apply-edit-router] 编辑 ${n} 行超 ${MAX_LINES} 行阈值：请改用 apply_edit` +
            `（lazy edit snippet，尽量带 check_cmd），格式见 apply-edit skill。豁免 APPLY_ROUTER_OFF=1`,
          );
        }
        if ((fails.get(file) || 0) >= MAX_FAILS) {
          log({ kind: "block-streak", file });
          throw new Error(
            `[apply-edit-router] ${file} 原生 edit 连续 ${MAX_FAILS} 次未命中：停止原样重试，` +
            `改用 apply_edit（语义定位），或重读文件后再编辑。`,
          );
        }
      } catch (e) {
        if (String(e?.message || "").startsWith("[apply-edit-router]")) throw e;
        // 其余异常 fail-open，不阻断编辑
      }
    };

    const after = async (event) => {
      try {
        if (String(event?.tool || "").toLowerCase() !== "edit") return;
        const file = fileOf(event?.input ?? {});
        if (!file) return;
        const out = String(event?.output?.output ?? event?.output ?? event?.result ?? "");
        if (/not found|did not match|no exact match|未找到|未命中/i.test(out)) {
          fails.set(file, (fails.get(file) || 0) + 1);
          log({ kind: "edit-miss", file, streak: fails.get(file) });
        } else {
          fails.delete(file);
        }
      } catch { /* fail-open */ }
    };

    if (typeof ctx?.tool?.hook === "function") {
      ctx.tool.hook("execute.before", before);
      try {
        ctx.tool.hook("execute.after", after);
        log({ kind: "registered", after: true });
      } catch {
        // after 钩子不可用时：阈值门禁仍生效，连败升级静默停用（日志可观测）
        log({ kind: "registered", after: false });
      }
      return;
    }
    // legacy/dev 线：v1 钩子映射（memory.ts 同款形态）
    return {
      "tool.execute.before": async (input) =>
        before({ tool: input?.tool, input: input?.input ?? input?.args }),
      "tool.execute.after": async (input, output) =>
        after({ tool: input?.tool, input: input?.input ?? input?.args, output: output?.output }),
    };
  },
};
