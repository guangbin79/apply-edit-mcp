# revert 撤销面的并发拓扑：per-file 锁护不到共享表（2026-12-14）

## 背景
ag-65b97b 给 `apply_edit` 加 revert_token 撤销面：APPLIED 成功后把 pre-image
（原文件字节）存内存表 `_pre_images`（key=uuid4().hex[:8]，value=(path, bytes)），
64 条 FIFO 逐出；带 token 同 path 重调 → 同文件锁内原子写回 → REVERTED。
FastMCP 把同步工具派给线程池，跨文件并发是设计内场景——这正是 per-file 锁存在的原因。

## 坑位（ocr round-1 两 medium）
`_store_pre_image`/`_revert` 只在 per-file 锁内动共享表：不同文件的调用互不互斥，
逐出循环 `del d[next(iter(d))]` 是 check-then-act——两线程同选最老键第二次 `del`
抛 KeyError，或 dict 尺寸变化抛 RuntimeError。且入表发生在编辑已落盘、check 已过
之后，异常逃逸即毁「失败时原文件字节不变」契约（编辑已生效却报 ERROR）。
撤销路的 `del _pre_images[token]` 同理可被另一文件的入表逐出打竞态。

## 收口
专用表锁 `_pre_images_lock` 全互斥所有表变更，锁序恒 file→pre_images（无反向，
无死锁）；撤销在表锁内复核+先扣 token（单次有效语义顺带闭合双撤竞态），I/O
移出表锁；读写失败分段各自如实报错，并声明 token 已消耗不可重试。

## 教训
- per-file 锁的隐含前提是「共享态变更只发生在锁内」——给共享结构加新写点时，
  先问它被哪把锁护着；混合锁拓扑必须显式声明锁序并全程单向。
- check-then-act 的逐出（next(iter)+del）不是原子的；要么专用锁包住整个复合变更，
  要么 pop+容错。
- 失败报文要覆盖全部已产生的副作用（含已扣的 token）：如实报错不止指磁盘状态。

## 代码指纹
server.py `_pre_images_lock`（表锁）、`_store_pre_image`（锁内入表+逐出）、
`_revert`（表锁内复核+先扣，读写分段报错）；
tests/test_apply.py `test_store_pre_image_threadsafe`（16 线程并发入表回归）。
