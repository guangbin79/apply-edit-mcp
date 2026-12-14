# 模型退化输出的门禁盲区：锚定校验防不了「缺得太多」（2026-12-14）

## 背景
ag-92ec93（审计 1-6）：主会话探针实证三类模型退化输出全部穿透既有门禁静默写盘——
①回显 snippet（折叠行未展开进 merged）→ 含字面折叠标记的残缺文件落盘；
②丢折叠头/尾 → 锚行按序仍在，APPLIED 静默截断（50 行写丢 10 行实测）；
③revert 撤销无外部修改复核，apply→原生 edit→revert 静默抹掉外部改动。

## 坑位
锚定校验（anchor_missing）只证「snippet 内容行 ⊆ merged 且按序」——它把折叠行排除在
锚集外（防复读原文误拦），于是恰好对三类退化失明：回显 snippet 的折叠行不在锚集；
丢头/丢尾后锚行仍按序在；中段大块丢失与锚行无关。同理，撤销路漏掉了 apply 路已有的
「文件被外部修改」staleness 门——同一仓两条写路径的守卫不对称。

## 收口（三重门＋撤销复核＋字节预算，全部写盘前干净失败）
- 泄漏门：merged 命中 FOLD_LINE_RE 且不在原文行集 → 拒（原文自带字面折叠行走同形豁免）。
- 头门：snippet 首行折叠 ⇒ merged 首行严格等于原文首行（无或分支——首行折叠语义＝首行必保留）。
- 尾门：merged 尾行=原文尾行，或（=末内容行 且 末内容行不在原文行集）——或分支只放行
  末行被替换；「末内容行在原文」时或分支恰是丢尾窗口，一行判据区分合法与退化。
- 半文件门：merged 行数×2 < 原文行数 → 拒（头尾俱全也拦中段大块丢失）；激活范围＝
  折叠且非纯删除（_fold_groups 组全空豁免；非折叠 snippet 组恒空＝全不激活，保持旧行为）。
- 撤销复核：pre-image 增存 post（merged.encode，与 atomic_write 同源），current != post
  即拒——绝不覆盖外部改动；token 先扣后复核，报文如实声明已消耗。
- 字节预算：REVERT_BYTES=256MB 按 raw+post 总量 FIFO 逐出——按条数封顶的内存表在变长
  载荷下不封内存（大文本文件 64 条即 OOM）。

## 教训
- 子序列包含性校验防「错」不防「缺」：证明 A⊂B 的门拦不住 B 被砍头去尾。补位置锚
  （折叠头尾⇒首尾行必保留）与体量锚（行数比例）是零成本近似，精度边界要在报文里
  给逃生口（大幅删减走整文件重写）。
- 折叠语义即守卫依据：折叠行承诺「此段原样保留」，直接推导出头尾门；纯删除豁免
  是该语义的合法反例，豁免判定必须与 entry 校验共用同一分组函数（_fold_groups）。
- 同仓多条写路径（apply/revert）的守卫要对称审计：给 A 路加 staleness 门时问一句
  B 路有没有同款。
- 按条数封顶的缓存要问载荷分布：变长大对象上条数上限不是内存上限。

## 代码指纹
server.py `_fold_groups`（共享分组）、泄漏/头尾/半文件三门块（_apply_edit 锚定后）、
`_store_pre_image(p, raw, post)` 三元组、`REVERT_BYTES`、`_revert` post 复核；
tests/test_apply.py `test_fold_leak_echo_rejected` / `test_fold_leak_literal_in_original_passes` /
`test_head_tail_drop_rejected` / `test_half_file_middle_drop_rejected` /
`test_revert_refuses_external_modification` / `test_revert_byte_budget_evicts`。
