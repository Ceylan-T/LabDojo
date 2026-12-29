# 在 LabWorld 中搬运一块空板

把空板 `P1` 从 `bench.start` 搬入 `clariostar_2` 的托盘，并留在托盘内。
可用 `{"action":{"command":"path","carrier":"P1","to":"clariostar_2.tray"}}` 预查路线。
将同一条指令的命令改为 `"command":"transfer"` 即可搬运。提交前请检查回执。

确认入机后提交 `{"submit":{"carrier":"P1","to":"clariostar_2.tray"}}`。
宿主会核对板的实际位置。只预查路线，或让动子停靠在 `dock.clariostar_2`，都不能算作入机。
