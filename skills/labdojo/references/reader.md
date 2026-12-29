# 本地比较两个孔的吸光度

以下命令用于普通 CLI。Harbor 或 EvalKit 评测先用 `labdojo help`，只执行工单允许的命令，不手动传 `--request-id`，不自行启停。若通过源码链接安装且 `PATH` 中没有 CLI，按 [Skill](../SKILL.md) 的说明在每一步使用同一个 `bin/labdojo` 绝对路径。

## 发现设备和板位

```sh
labdojo start
labdojo help
labdojo task
labdojo list --kind plates
labdojo instrument list --action read_absorbance
labdojo lab stations --action read_absorbance
```

默认实验室有 182 台设备，涉及 97 种资产。`clariostar_1` 和 `clariostar_2` 是两台独立读板仪。以下假定本局的 `P1` 在起始台，可用读板仪是 `clariostar_2`。若板已就位，跳过搬板。

```sh
labdojo describe clariostar_2 --available
labdojo describe clariostar_2 read_absorbance
labdojo read clariostar_2
labdojo lab path --carrier P1 --to clariostar_2
```

## 搬板和测量

路径预览不改变板位。确认设备可用、路线可达，预算足够完成转运、测量和等待。默认自动模式下可执行下面的命令。

```sh
labdojo transfer P1 --to clariostar_2
labdojo read clariostar_2
```

`clariostar_2.tray` 是托盘，`dock.clariostar_2` 是环线停靠位。新版在 `lane.clariostar_2` 通行，可在 `queue.clariostar_2` 等待。动子驶入停靠位后，机械臂直接从动子上取板送进托盘。逐段模式下，根据路径回执的 `steps` 逐一执行 `labdojo call MOVER ACTION --carrier P1 --to PORT`，检查实际落位。自定义工作站若没有路径命令，先查 `labdojo list --kind ports` 中的路线和相应设备的 `describe`。

确认读板仪内的板号是 `P1`。只有托盘打开且支持 `close_tray` 时才关托盘。读板前检查波长和孔位。

```sh
labdojo call clariostar_2 close_tray
labdojo call clariostar_2 read_absorbance --wavelength 450 --wells A1,A2
```

## 取回数据

将下面的 `JOB` 替换为刚收到的完整作业号，保留斜杠。等待完成后再取数。

```sh
labdojo status JOB
labdojo wait JOB
labdojo result JOB
```

按 `well` 匹配两个孔。只比较状态为 `ok` 且 `absorbance_od` 有效的读数。单次测量耗时取 `finished_s - started_s`，整段操作耗时取首末回执的 `time_s` 之差。复查同一作业不会生成独立重复测量。

本次由你新建的默认会话用 `labdojo stop` 清理。使用 `labdojo start --session demo` 时，每条查询和操作都改用 `labdojo --session demo ...`，结束用 `labdojo stop --session demo`。不要停止收到 `already_running` 的已有会话。
