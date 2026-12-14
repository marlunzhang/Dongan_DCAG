# 外置数据库驱动目录（`drivers/`）

本目录用于按官方许可存放不随工作台预置打包的闭源或依赖本地 C 客户端的数据库驱动。工作台在执行直连只读扫描和 `dcf-collect` 时会自动探测以下路径。

## 内置与外置驱动边界

| 数据库 | 加载方式 | 平台支持 | 缺失时的降级路径 |
|---|---|---|---|
| MySQL / MariaDB | 内置 `PyMySQL`（纯 Python） | Windows / macOS | 导出只读元数据 SQL 脚本 |
| PostgreSQL | 内置 `psycopg`（二进制轮子） | Windows / macOS | 导出只读元数据 SQL 脚本 |
| Oracle 12c+ | 内置 `oracledb` Thin 模式 | Windows / macOS | 导出只读元数据 SQL 脚本 |
| SQL Server | 内置 `python-tds`（纯 Python） | Windows / macOS | 导出只读元数据 SQL 脚本 |
| 达梦 DM8 | 外置 `dmPython` + DM8 客户端库 | 仅保证 Windows | 自动返回达梦只读导出 SQL 脚本 |
| 人大金仓 KingbaseES | 外置 `ksycopg2`（区分 PG / Oracle 模式） | 仅保证 Windows | 自动返回金仓对应模式只读导出 SQL 脚本 |
| Oracle 11g（Thick 模式） | 外置 Oracle Instant Client | Windows / macOS（需匹配架构） | 自动返回 Oracle 只读导出 SQL 脚本 |

## 推荐目录结构

可通过环境变量 `DCF_DRIVERS_DIR` 覆盖默认目录。默认布局如下：

```text
drivers/
├── dm/
│   ├── dmPython*.pyd / dmPython*.so
│   └── dmdpi.dll / dm* 客户端动态库（按达梦官方安装包说明放置）
├── kingbase/
│   ├── ksycopg2/          # 人大金仓 Python 驱动包
│   └── libkci.dll / 配套客户端库
└── oracle/
    └── instantclient/     # Oracle 11g 所需 Instant Client（含 oci.dll / libclntsh.*）
```

也可直接将 Python 驱动包放入 `drivers/` 根目录。

## 注意事项

1. **只读红线**：即使配置了直连驱动，工作台仍强制只读元数据查询（不执行全表 `COUNT(*)`，不写库）。
2. **离线交付推荐**：如客户现场不具备直连条件、缺少对应 Python 版本（3.11 / 3.12）的原生驱动，或操作机为 macOS，请直接使用工作台「只读 SQL 脚本库」导出对应 SQL 发客户运维执行，再将导出的 CSV 回导工作台完成对账。
3. **不随代码库分发**：`.gitignore` 忽略本目录下的二进制库与驱动包，仅保留本说明文件。
