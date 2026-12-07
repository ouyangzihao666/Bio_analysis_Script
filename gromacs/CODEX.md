# CODEX 编排 mdkit 指南

本文档说明 Codex（或任何自动化代理）如何安全地规划、执行、监测和干预 mdkit 模拟运行。

## 接口约定

- 所有子命令支持 `--json`，输出为 UTF-8 JSON，字段稳定（`run`/`systems`/`steps`/`summary`/`failures`）
- 退出码：`0` 成功；`1` 配置/环境错误；`2` 有步骤失败；`130` 用户中断
- 步骤状态：`pending / running / done / skipped / failed / stale / awaiting_input / interrupted`
- 体系状态：`pending / running / done / failed / paused / interrupted`
- 步骤键：`steps` 字典与状态输出以“出现键”为键（`%02d_<name>`，如 `08_em`、`12_nvt`）；同名步骤多次出现时每个出现独立记录状态/签名，互不覆盖；旧版按步骤名存储的 run_status 会在下次运行时自动迁移
- 步骤定位：`retry/skip/rollback/clean/--from/mdp-show` 的 `<step>` 支持 步骤键（`08_em`）、步骤名（`em` = 同名第一个）、`名称#N`（`em#2` = 同名第 N 个）
- 虚拟门：步骤声明 `virtual: true`（或显式 `gate_id`）后只做暂停标记，不占步骤编号、不建目录、不进 `steps`；状态存于 `sys_entry["gates"]`，键为 `manual_check#<gate_id>`，值为 `pending`/`released`，门引用统一为 `manual_check#<数字>`（数字可自定义且工作流内唯一，缺省按出现顺序自动分配）。放行用 `mdkit skip result <system> manual_check#5`；`retry/rollback` 重跑门前的步骤会自动把门重新设防为 `pending`；`clean --from` 也接受门引用（清理门之后的步骤，门状态不变）
- 同名步骤链式：em/nvt/npt/md 内置 `chain_inputs`，多次出现时自动接续上一次输出（steep→cg→…），`--from` 也可用 `em#2` 精确续跑
- `mdkit status --json` 对运行中的 mdrun 注入 `progress`：`{step, time_ps, nsteps, percent}`
- 运行目录：`work_dir`（来自 systems.yaml `work_dir` 或 `--work-dir`），状态文件 `run_status.json`，锁文件 `.mdkit.lock`
- 渲染后的 mdp 是步骤输出：每步的 `minim.mdp`/`nvt.mdp`/`ions.mdp` 等写在步骤目录（`run_status.json` 中该步 `outputs.mdp`），`grompp -f` 指向它；改 `mdp_overrides` 会让该步签名变化并重算
- `plan --script` / `--script-dir` 输出可执行 bash 脚本（按步骤分段：目录准备 → mdp 渲染/纯 Python 处理 → 外部命令 → 提交产物）。脚本与 `mdkit run` 共用同一份命令与处理函数定义，但不写 `run_status.json`，因此没有签名失效检测与 `-cpi` 续跑；需要这些能力仍用 `mdkit run`
- 拆分步骤：`split_complex`（PyMOL，复合物→蛋白+内嵌配体）、`split_ligand`（确定性解析器）、`pymol_split_ligand`（PyMOL 配体拆分），输出 logical 分别为 `split_protein_pdb`/`split_ligand_pdb:<name>` 与 `ligand_mol:<name>`；`protein_prep`/`ligand_prep` 自动优先消费拆分产物
- 等待选择：步骤抛 `ChoiceError` 时进入 `awaiting_input` 并记录 `st["choice"]`（question+candidates），用 `ctl retry <system> <step> --select <key>` 回答；回答写入 `st["choice_answer"]` 并在重跑时注入步骤
- 离子索引：`ions` 步骤的 `positive_ion`/`negative_ion` 为必要参数（无默认值），`index` 步骤据此生成 `Ion` 索引组

## 编排闭环

```bash
# 0. 环境检查（缺失工具会在 JSON 中给出 required/warn 标记）
mdkit doctor --json

# 1. 规划：确认步骤、目录、参数、mdp 与每条真实命令（不产生副作用）
mdkit plan -w configs/workflow_complex.yaml -s configs/systems.yaml --json
#    需要人工逐步执行时，输出可直接运行的脚本（<输出目录>/<体系>.sh）
mdkit plan -w configs/workflow_complex.yaml -s configs/systems.yaml --script-dir ./plan_scripts

# 2. 执行（可与 tmux 结合；同一 run 目录只允许一个执行进程）
mdkit run -w configs/workflow_complex.yaml -s configs/systems.yaml --json

# 3. 轮询状态（状态文件原子写入，可安全并发读）
mdkit status result --json
#    也可指向父目录（bench 的 out/<测试>/），自动发现所有子 run 并显示

# 4. 失败时取报告：出错步骤、命令、退出码、stderr 尾部
mdkit report result --json

# 5. 干预放行（确认 manual_check / 修复输入后）
mdkit skip result <system> <step> --reason "修复了配体电荷" [--output logical=path]

# 6. 重跑 / 回退 / 清理
mdkit retry result <system> <step>        # <step> 可用 08_em / em / em#2
mdkit retry result <system> <step> --select <key>   # 同名配体歧义选择
mdkit rollback result <system> <step>
mdkit clean result <system> --from <step> --yes   # 删除失效输出，谨慎使用；<step> 同上支持 08_em / em / em#2

# 7. 断点续跑 / 强制重跑
mdkit run -w ... -s ... --from <step> --force

# 8. 并发运行（资源槽位：槽位参数为 mdrun 额外参数，原样透传）
mdkit batch -w ... -s ... --work-dir-base ./batch \
  --slot "-ntomp 32 -gpu_id 1 -pinoffset 64" \
  --slot "-ntmpi 1 -ntomp 32 -gpu_id 0"

# 9. 基准测试（串行测试套件 + 3-7ns 窗口采样 GPU/CPU）
mdkit bench -w ... -s ... --work-dir-base ./bench --suite bench.yaml
```

`mdkit batch/bench` 的槽位参数与用户 extra_args 经**选项级去重合并**（gmx 不接受重复选项），
槽位按空闲状态分配，并发数 = 槽位数。bench 输出每个测试的 `benchmark.json`
（per-GPU 平均利用率、per-体系平均 CPU%、墙钟）。

## 批量队列（ctl / watch）——统一控制入口

`mdkit ctl` 是状态查询、队列控制、执行控制的统一入口；`mdkit watch` 是常驻执行器，
消费 `queue.json`，在“体系可启动（含人工干预后）+ 全局并发未满 + run 锁空闲”时自动
调用 `mdkit run`。适合“失败 → 人工修复 → retry → 自动补跑”的批量 MD 场景。

```bash
# 0. 建队列（slots/concurrency 来自 systems.yaml 顶层；--slot 可追加，数字自动续编）
mdkit ctl init -w configs/workflow_complex.yaml -s configs/systems.yaml \
  --work-dir-base ./batch [--concurrency 4]

# 1. 启动执行器（后台；日志 work_dir_base/watch.log）
mdkit ctl exec start -q ./batch/queue.json [--interval 3] [--repair-timeout 30]

# 2. 状态查询（每体系进度、模板占用、next-action 提示）
mdkit ctl status -q ./batch/queue.json --json
mdkit ctl exec status -q ./batch/queue.json   # watch 是否在跑

# 3. 队列控制
mdkit ctl queue list/hold/release/add/remove -q ./batch/queue.json --system <name>
mdkit ctl queue sync -q ./batch/queue.json    # 按 systems.yaml 增删/刷新绑定

# 4. 人工修复后干预（运行中体系默认优雅中断+checkpoint 续跑；--force 从头重跑）
mdkit ctl retry  -q ./batch/queue.json <system> [<step>] [--force]   # [<step>] 支持 em / 08_em / em#2
mdkit ctl skip   -q ./batch/queue.json <system> <step> --reason "..."
mdkit ctl rollback / clean -q ./batch/queue.json <system> ...

# 5. 停止执行器（首次：停止接收新任务，等在跑任务结束；再次：强制终止在跑任务，
#    含 gmx 子进程；stop 后约 2 秒内收尾退出，watch 退出码 130）
mdkit ctl exec stop -q ./batch/queue.json
```

复合物工作流示例步骤：`env_check` → `split_complex` → `split_ligand`（或 `pymol_split_ligand`）
→ `protein_prep` → `ligand_prep` → `complex_merge` → ...。拆分步骤建议设 `on_failure: pause`；
多分子 mol2/sdf 未匹配时步骤报错列出分子名并暂停，同名歧义用 `--select` 选择。

资源模型：`systems.yaml` 顶层 `slots` 是**可复用模板池**
（`0: "-ntmpi 1 -ntomp 32 -gpu_id 0"`，缺省单模板空参数），`concurrency` 为并发上限
（默认 = 模板数，可大于模板数，同一模板承载多个并发 job，需用户用 pinoffset 错开）；
每体系 `slot: N` 为显式绑定（缺省任意空闲模板，未绑定取占用最少模板）。
步骤级额外参数在 `workflow.yaml` 中指定：步骤级 `extra_args` 或
`params.extra_args`（步骤级优先）。未指定则该步骤无额外参数，指定则附加到
该步骤的命令。额外参数先传给步骤，由步骤决定处理方式：透传步骤
（box/solvate/em/nvt/npt/md/index/traj_correct）原样附加到其 gmx 命令
（em/nvt/npt/md 附加到 mdrun，index 当前为纯 Python 实现、暂无命令可附加），
其余步骤（env_check/protein_prep/ligand_prep/分析等）接受但忽略。
并发模式下步骤自身 extra_args 优先于槽位参数（冲突时步骤参数生效），
未指定 extra_args 的模拟步骤仍使用体系槽位参数。EM 步骤始终剥离
`-update gpu`（该选项只支持 md 积分器）。

模拟步骤还支持 `params.grompp_args`，只修改 `gmx grompp` 的参数，按选项级
“后者覆盖前者”合并。例如把 EM 的参考结构固定为离子化后的结构：

```yaml
- step: em
  params:
    grompp_args: "-r ../../09_ions/{system}_solv_ions.gro"
```

这里的 `{system}` 会替换为体系名；`{cwd}`、`{step_dir}`、`{run_dir}` 也可用。
相对路径从该步的 `.stage` 目录解析；`mdkit run` 会展开通配符，匹配多个文件或
运行时匹配零个文件都会直接报错。生成 `plan` 脚本时优先使用 `{system}` 和精确
文件名，避免 shell 引号影响通配。需要把参数传给 `gmx mdrun` 时继续使用
`extra_args`。

干预语义：对正在运行的体系，`ctl retry` 默认由 watch 发 SIGTERM 优雅中断（mdrun 写
checkpoint），应用干预后以 `-cpi` **从中断点续跑**；`ctl retry --force`（或 `ctl force`）
等同 Ctrl+C，中断后该 step **从头重跑**（修复输入/参数后使用）。

watch 退出码：`0` 全部完成；`2` 存在 repair-timeout/失败（`--repair-timeout` 默认 30min，
`--max-wait` 到期亦为 2）；`130` 人工停止（stop 标记/信号）。单 run 监督：
`mdkit watch <run_dir>`（串行，manual_check/失败暂停放行后自动继续）。

## 安全规则（Codex 必须遵守）

1. **不修改用户模板与输入**：mdp 覆盖只渲染到步骤目录副本；需要改输入时先 `ctx.copy_input()` 到步骤目录再改。
2. **回退只失效、不删除**：`rollback` 不删文件；删除必须显式 `clean --yes`，生产轨迹删除前先向用户说明。
3. **坏运行不覆盖好输出**：步骤失败后正式目录保持原状（事务化），不要用 `rm` 手动清理；用 `clean`。
4. **不绕过 `ctx.run_gmx()`**：外部步骤也必须经统一的命令执行器（无 shell、超时、日志、组选择校验）。
5. **干预点**：`awaiting_input` 状态必须先 `skip`（放行）或 `retry`（重跑），不要直接改 `run_status.json`。
6. **环境**：用 `mdkit` conda 环境（见 README 环境要求）执行；`doctor` 明确报缺失的工具不要硬跑配体步骤；复合物体系需 pymol。

## 状态机速查

```
pending → running → done
                ↘ failed ──(on_failure=pause)──▶ awaiting_input ──skip──▶ skipped
                ↘ failed ──(continue)──▶ 本体系剩余步骤 skipped，其他体系继续
done ──(参数/输入变化)──▶ stale（重算）
running ──(SIGINT/SIGTERM)──▶ interrupted（可 --from 续跑）
失败/同名歧义 ──(on_failure=pause / ChoiceError)──▶ awaiting_input ──(retry / retry --select)──▶ pending
```
