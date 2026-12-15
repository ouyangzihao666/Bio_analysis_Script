# CODEX 编排 mdkit 指南

本文档说明 Codex（或任何自动化代理）如何安全地规划、执行、监测和干预 mdkit 模拟运行。

## 接口约定

- 所有子命令支持 `--json`，输出为 UTF-8 JSON，字段稳定（`run`/`systems`/`steps`/`summary`/`failures`）
- mdkit 版本格式为 `年份.月日.当日更新次数`，使用 `YY.MMDD.N`。例如 2026-12-10
  当天第一次更新为 `26.1210.1`，当天第三次更新为 `26.1210.3`。同一自然日每次完成并交付的
  代码更新递增最后一位；日期变化后从 `.1` 重新开始
- `mdkit.__version__` 与 `pyproject.toml` 必须保持一致。`run_status.json`、`plan --json`、
  `queue.json`、运行报告和生成脚本记录 `mdkit_version`
- `run_status.json` 的 `run` 和每个步骤状态只记录 `mdkit_version`，不输出步骤版本。
  Step 的 `version` 仅用于内部实现版本和缓存签名，不写进用户可见状态
- 内置具体 Step 的 `version` 同样采用 `YY.MMDD.N`。未修改逻辑的历史脚本按最后一次提交日期
  和当日该文件变更次数回填；本次新增或修改逻辑的步骤使用当前日期版本。外部脚本保持向后兼容，
  不强制修改历史版本格式；`new-step` 会按当天首次版本自动生成
- 步骤加载优先级固定为：内置步骤先注册，`steps_dir` 下的外部同名步骤后注册并覆盖内置实现。
  因此生产 workflow 只要保留 `steps_dir`，外部同名脚本始终优先
- workflow 与 systems YAML 不设置 schema 版本字段；字段错误、未知参数和非法配置继续由现有
  `ConfigError` 校验流程处理
- 退出码：`0` 成功；`1` 配置/环境错误；`2` 有步骤失败；`130` 用户中断
- 步骤状态：`pending / running / done / skipped / failed / stale / awaiting_input / interrupted`
- 体系状态：`pending / running / done / failed / paused / interrupted`
- 步骤键：`steps` 字典与状态输出以“出现键”为键（`%02d_<name>`，如 `08_em`、`12_nvt`）；同名步骤多次出现时每个出现独立记录状态/签名，互不覆盖；旧版按步骤名存储的 run_status 会在下次运行时自动迁移
- 步骤定位：`retry/skip/rollback/clean/--from/mdp-show` 的 `<step>` 支持 步骤键（`08_em`）、步骤名（`em` = 同名第一个）、`名称#N`（`em#2` = 同名第 N 个）
- 虚拟门：步骤声明 `virtual: true`（或显式 `gate_id`）后只做暂停标记，不占步骤编号、不建目录、不进 `steps`；状态存于 `sys_entry["gates"]`，键为 `manual_check#<gate_id>`，值为 `pending`/`released`，门引用统一为 `manual_check#<数字>`（数字可自定义且工作流内唯一，缺省按出现顺序自动分配）。放行用 `mdkit skip result <system> manual_check#5`；`retry/rollback` 重跑门前的步骤会自动把门重新设防为 `pending`；`clean --from` 也接受门引用（清理门之后的步骤，门状态不变）
- 同名步骤链式：em/nvt/npt/md 内置 `chain_inputs`，多次出现时自动接续上一次输出（steep→cg→…），`--from` 也可用 `em#2` 精确续跑
- 工作流图指纹：`run_status.json` 记录 workflow 指纹；步骤顺序/目录/虚拟门变化时，旧状态会备份为
  `run_status.<时间>.bak.json` 并按当前 workflow/systems 非破坏重置。systems 增删时同名体系保留状态，
  新增体系初始化，移除体系归档后退出活动状态
- `mdkit status --json` 对运行中的 mdrun 注入 `progress`：`{step, time_ps, nsteps, percent}`
- 运行目录：`work_dir`（来自 systems.yaml `work_dir` 或 `--work-dir`），状态文件 `run_status.json`，锁文件 `.mdkit.lock`
- 默认执行直接写入步骤目录，不创建 `.stage`。`run/resume/plan/batch/ctl exec start` 增加 `--safe` 后启用
  `.stage` 事务模式：外部命令在临时目录执行，成功后才提交产物
- 渲染后的 mdp 是步骤输出：每步的 `minim.mdp`/`nvt.mdp`/`ions.mdp` 等写在步骤目录（`run_status.json` 中该步 `outputs.mdp`），`grompp -f` 指向它；改 `mdp_overrides` 会让该步签名变化并重算
- `plan --script` / `--script-dir` 输出可执行 bash 脚本。脚本用 `WORK_DIR`、`SYSTEM`、`SYSTEM_DIR`、
  `STEP_DIR`、`STAGE`、`SYSTEM_SLOT`、`SLOT_ARGS` 变量组织命令；默认直接写步骤目录，`SAFE=1`
  时使用 `.stage`。虚拟门使用交互式 `read` 暂停，按 Enter 继续；设置 `MDKIT_AUTO_RELEASE=1`
  可自动放行。脚本不写 `run_status.json`，因此没有签名失效检测与 `-cpi` 续跑；需要这些能力仍用 `mdkit run`
- 生成脚本头部记录 `# mdkit version: <版本>`；不记录 workflow/systems schema 版本，也不记录
  步骤实现版本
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
mdkit resume -w ... -s ...                    # 每个体系从自己的首个未完成步骤继续
mdkit resume -w ... -s ... --from md          # 指定起点，目标及下游失效后重跑
mdkit run -w ... -s ... --from <step> --force

# 8. 并发运行（资源槽位：槽位参数为 mdrun 额外参数，原样透传）
mdkit batch -w ... -s ... --work-dir ./batch \
  --slot "-ntomp 32 -gpu_id 1 -pinoffset 64" \
  --slot "-ntmpi 1 -ntomp 32 -gpu_id 0"

# 9. 基准测试（串行测试套件 + 3-7ns 窗口采样 GPU/CPU）
mdkit bench -w ... -s ... --work-dir ./bench --suite bench.yaml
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
  --work-dir ./batch [--concurrency 4]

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
    grompp_args: "-r {SYSTEM_DIR}/09_ions/{SYSTEM}_solv_ions.gro"
```

`grompp_args` 支持以下变量，名称与生成脚本中的 shell 变量一致：

| YAML 写法 | 脚本变量 | 含义 |
|---|---|---|
| `{SYSTEM}` | `${SYSTEM}` | 当前体系名 |
| `{WORK_DIR}` | `${WORK_DIR}` | 工作目录基址 |
| `{SYSTEM_DIR}` | `${SYSTEM_DIR}` | 单体系运行根目录 |
| `{STEP_DIR}` | `${STEP_DIR}` | 当前步骤目录 |

同一步骤目录内的文件直接写文件名。相对路径从 `grompp` 实际执行目录解析，默认是
步骤目录，`--safe` 模式是 `.stage` 目录。`mdkit run` 会展开通配符，匹配多个文件或
运行时匹配零个文件都会直接报错。生成 `plan` 脚本时会将这些变量还原为对应的
shell 变量，并优先使用精确文件名，避免 shell 引号影响通配。需要把参数传给
`gmx mdrun` 时继续使用 `extra_args`。

干预语义：对正在运行的体系，`ctl retry` 默认由 watch 发 SIGTERM 优雅中断（mdrun 写
checkpoint），应用干预后以 `-cpi` **从中断点续跑**；`ctl retry --force`（或 `ctl force`）
等同 Ctrl+C，中断后该 step **从头重跑**（修复输入/参数后使用）。

`mdkit resume` 与 `run --from` 的区别：

- `resume` 按 run_status 独立寻找每个体系的首个未完成步骤。
- 首版仅 `md` 声明 `supports_resume=True`，会查找 `.stage` 或稳定 `.resume` 中的 cpt，
  校验步骤签名后注入 `-cpi`；em/nvt/npt 和其他步骤从头重跑。
- checkpoint 使用前会与当前输入、mdp 和参数签名比较；不兼容时自动忽略并重跑。
- `ctl resume -q queue.json [--system NAME] [--from STEP]` 准备队列续跑，但不会自动启动 watch；
  随后执行 `ctl exec start`。
- `plan --script` 当前不支持断点续跑；需要 checkpoint resumption 时必须使用 `mdkit resume`。
- 新增步骤必须在 `Step.supports_resume` 中明确声明能力，并在支持时实现
  `find_resume_checkpoint(ctx)`。

## 混合溶剂 `cosolvent`

`cosolvent` 必须在 `box` 之后、`solvate` 之前：

```yaml
- step: box
- step: cosolvent
  params:
    itp: inputs/BDO_GMX.itp
    gro: inputs/BDO_GMX.gro
    name: BDO
    concentration: 10
    unit: "v/v%"
    density: 1.0053
    mw: 90.12
    fraction_tolerance: 0.001
    seed: 1
- step: solvate
  params:
    solvent: spc216.gro
```

数量接口使用 `concentration + unit`，优先级为 `nmol` > `concentration`。
`nmol` 直接指定分子数；其他单位按蛋白外部溶剂相计算：

| `unit` | 含义 |
|---|---|
| `mol/L` | 每升溶剂中的摩尔数 |
| `g/L` | 每升溶剂中的质量 |
| `v/v%` | 组分液体体积 / 总溶剂体积 |
| `w/v%` | 组分质量 / 总溶剂体积（g/100 mL） |
| `v/w%` | 组分液体体积 / 总溶剂质量（mL/100 g） |
| `w/w%` | 组分质量 / 总溶剂质量 |

`density` 和 `mw` 用于分子体积与质量换算。百分比单位要求 `0 < concentration < 100`。
旧工作流中的 `molarity` 自动映射为 `unit: mol/L`，`volume_fraction: 0.1`
自动映射为 `concentration: 10, unit: "v/v%"`。`volume_fraction_basis: box`
仍可用于复现历史总盒体积算法。

多共溶剂组分通过连续多个 `cosolvent` 步骤表示，后一个步骤自动读取前一个步骤的
`mixed_gro/mixed_top` 和累计溶剂组成：

```yaml
- step: cosolvent
  params:
    itp: inputs/BDO_GMX.itp
    gro: inputs/BDO_GMX.gro
    name: BDO
    concentration: 10
    unit: "v/v%"
    density: 1.0053
    mw: 90.12
- step: cosolvent
  params:
    itp: inputs/DMSO_GMX.itp
    gro: inputs/DMSO_GMX.gro
    name: DMSO
    concentration: 5
    unit: "v/v%"
    density: 1.1004
    mw: 78.13
- step: solvate
```

每个组分都需要提供自己的 `density` 和 `mw`，后续步骤用它们恢复累计溶剂体积和质量。
共溶剂分子名在同一工作流内必须唯一。

按溶剂相计算的体积分数关系为：

```text
v_i = MW_i / (density_i * N_A) * 1e21   # nm^3
volume_fraction_BDO = N_BDO*v_BDO / (N_BDO*v_BDO + N_SOL*v_SOL)
```

`cosolvent` 会在当前步骤目录创建临时校准目录，使用下游 `solvate` 步骤配置的
`params.solvent` 水盒（默认 `spc216.gro`）先做纯水预填，再执行最多三轮共溶剂/补水
预演。默认允许 `fraction_tolerance: 0.001`，即体积分数误差不超过 0.1 个百分点。
临时目录无论成功失败都会自动删除。

`solvate` 检测到工作流上游存在 `cosolvent` 时自动读取 `mixed_gro/mixed_top`，否则
继续读取普通 `box_gro`。共溶剂工作流会额外生成 `<system>_solvate.json`，从最终
`[ molecules ]` 记录实际 BDO/SOL 数、溶剂相体积分数和摩尔浓度。拓扑会复制输入 top、
去重 atomtype、幂等插入共溶剂 ITP，并在 `[ molecules ]` 末尾追加分子数。输入 top
不会被修改。

计算关系：

```text
N = f(concentration, unit, V_solvent, M_solvent, MW, v_component)
```

watch 退出码：`0` 全部完成；`2` 存在 repair-timeout/失败（`--repair-timeout` 默认 30min，
`--max-wait` 到期亦为 2）；`130` 人工停止（stop 标记/信号）。单 run 监督：
`mdkit watch <run_dir>`（串行，manual_check/失败暂停放行后自动继续）。

## 安全规则（必须遵守）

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
