# mdkit 更新日志

## 26.1213.4 - 2026-12-13

- `cosolvent` 新增 `concentration` 与 `unit`，支持 `mol/L`、`g/L`、`v/v%`、`w/v%`、`v/w%`、`w/w%`。
- 旧 `molarity`、`volume_fraction` 自动映射到新接口；`volume_fraction_basis: box` 保留历史算法。
- 支持连续多个 `cosolvent` 步骤，后一步自动串联前一步的结构、拓扑和累计溶剂组成。
- `solvate` 组成报告支持多个共溶剂组分，并记录各组分分子数、质量、体积和累计体积分数。
- cosolvent 与 solvate 步骤版本更新为 `26.1213.4`。

## 26.1213.3 - 2026-12-13

- `cosolvent` 的默认 `volume_fraction` 改为按蛋白外部溶剂相计算，排除 solute 占位带来的偏差。
- `molarity` 同样使用纯水预填校准得到的溶剂体积。
- 校准在当前 `cosolvent` 步骤目录内执行，使用下游 `solvate.params.solvent` 水盒，结束后自动删除临时目录。
- 新增可选参数 `volume_fraction_basis`、`water_density`、`water_mw` 和 `fraction_tolerance`，默认容限为 `0.001`。
- `volume_fraction_basis: box` 可复现旧的总盒体积分数行为。
- `solvate` 新增共溶剂组成报告 `<system>_solvate.json`，记录实际 BDO/SOL 分子数和溶剂相体积分数。
- cosolvent 与 solvate 步骤版本更新为 `26.1213.3`。

## 26.1213.2 - 2026-12-13

- `grompp_args` 路径变量统一为脚本同名形式：`{SYSTEM}`、`{WORK_DIR}`、`{SYSTEM_DIR}`、`{STEP_DIR}`。
- 普通运行与批量单体系运行采用一致的 `WORK_DIR`、`SYSTEM_DIR` 解析规则。
- 生成脚本会将工作流变量还原为 `${WORK_DIR}`、`${SYSTEM_DIR}`、`${STEP_DIR}`。
- `{run_dir}`、`{cwd}` 不再作为工作流路径变量；同一步骤目录中的文件直接写文件名。
- em/nvt/npt/md 步骤版本更新为 `26.1213.2`。

## 26.1213.1 - 2026-12-13

- 修复批量/队列单体系运行目录重复嵌套 SYSTEM 的问题。
- `run_dir=batch/SYSTEM` 时步骤目录现在直接为 `run_dir/step`，不再生成 `run_dir/SYSTEM/step`。
- 文件 registry、步骤目录、进度解析、clean/retry 和断点续跑统一使用同一体系目录解析规则。
- em/nvt/npt/md 步骤版本更新为 `26.1213.1`。

## 26.1211.1 - 2026-12-11

- 统一批量与队列入口的工作目录参数名为 `--work-dir`。
- `run`、`resume`、`plan`、`batch` 和 `ctl exec start` 新增 `--safe`。
- 默认执行直接在步骤目录写入产物；`--safe` 才启用 `.stage` 事务暂存与提交。
- 生成的 shell 脚本使用 `WORK_DIR`、`SYSTEM`、`STEP_DIR`、`STAGE`、`SLOT_ARGS` 等变量组织命令。
- 生成脚本中的虚拟门改为真实交互暂停，按 Enter 继续，支持 `MDKIT_AUTO_RELEASE=1` 自动放行。
- 进度和中断 checkpoint 检测同时兼容直接步骤目录与 `.stage`。

## 26.1210.1 - 2026-12-10

本次更新引入混合溶剂体系、生产 MD 断点续跑、内置蛋白位置约束步骤，以及新的日期版本规范。

### 新功能

- 新增 `cosolvent` 内置步骤，在 `box` 之后、`solvate` 之前插入共溶剂分子。
- `cosolvent` 支持 `nmol`、`molarity`、`volume_fraction` 三种数量模式。
- 从真实 GRO 盒子向量计算体积，兼容正交盒和三斜盒。
- 使用 `gmx insert-molecules` 插入共溶剂，并通过 GRO 原子数差分校验实际插入数量。
- `cosolvent` 生成共溶剂拓扑副本、混合 GRO、混合拓扑和 JSON 报告。
- 拓扑处理支持重复 atomtype 去重、缺失 atomtype 合并、include 幂等和输入拓扑保护。
- `solvate` 根据工作流上游是否存在 `cosolvent`，自动选择 `mixed_gro/mixed_top` 或普通 `box_gro`。
- 新增 `mdkit resume`，默认让每个体系从首个未完成步骤继续。
- 新增 `mdkit ctl resume`，支持通过 watch 队列执行续跑干预。
- `mdkit resume --from STEP` 支持指定起点并使目标及下游失效。
- 首版仅 `md` 步骤声明 `supports_resume=True`，支持 checkpoint 签名校验和 `-cpi` 续跑。
- 将 `protein_posre` 收编为内置步骤，支持多级 `POSRES_PROT_*` 位置约束。

### 执行与状态

- 外部步骤继续优先于同名内置步骤。
- workflow 增加步骤图指纹；步骤顺序、目录或虚拟门变化时，旧 `run_status.json` 会备份并非破坏重置。
- systems 增删时，同名体系保留状态，新增体系初始化，移除体系从活动状态清除。
- 命令执行结果现在通过 `StepContext.command_results` 返回，状态文件仍只保留失败输出尾部。
- 修复 mdrun 总步数读取，进度百分比现在从真实步骤目录中的 MDP 获取。
- 新增步骤必须显式声明是否支持断点续跑。

### 版本规范

- mdkit 应用版本改为 `YY.MMDD.N` 格式。
- 本次版本为 `26.1210.1`。
- 内置具体 Step 使用同一日期版本格式，版本仅参与内部签名，不写入用户可见状态。
- `run_status.json`、`plan`、`queue`、报告和生成脚本只记录一次 `mdkit_version`。
- workflow 与 systems 不增加 schema 版本字段，配置错误继续走现有校验流程。
- `new-step` 自动按当天首次版本生成步骤版本。

### 兼容与验证

- 外部历史步骤版本仍可加载，不强制迁移旧格式。
- 新增共溶剂和蛋白位置约束示例配置。
- 完整测试套件通过。
- 真实生产三斜盒和 FME+BDO 拓扑合并验证通过。
