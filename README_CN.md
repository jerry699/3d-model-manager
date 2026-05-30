# ModBox — 3D 模型管理器

macOS 桌面端 3D 打印模型管理工具。支持 STL / OBJ / 3MF 文件的导入、预览、分类管理，一键发送到 OrcaSlicer 或 BambuStudio。

## 功能

- **多格式支持** — 导入 STL、OBJ、3MF 文件，支持批量选择和拖拽
- **3D 实时预览** — 双击模型全屏查看，支持旋转（XYZ 轴）、缩放、线框模式
- **收藏集与文件夹** — 按收藏集和子文件夹分类管理模型，侧栏可折叠
- **缩略图与几何体缓存** — 服务端预解析 3MF 文件，二进制几何体缓存，刷新后秒开
- **内容寻址存储** — 文件按 SHA256 哈希存储，自动去重
- **打印参数管理** — 记录打印机、层高、喷嘴、耗材等参数，3MF 自动提取元数据
- **NAS 网络存储** — 支持 WebDAV / SMB 挂载，远程浏览导入
- **回收站** — 删除的模型进入回收站，可恢复或永久删除
- **一键切片** — 右键菜单直接发送到 OrcaSlicer 或 BambuStudio
- **导出/导入备份** — 完整 ZIP 备份，包含所有模型和元数据
- **全选功能** — 支持在全部模型、收藏集、文件夹中一键全选

## 快速开始

### 开发模式（浏览器访问）

```bash
python3 server.py
# 打开 http://localhost:8765
```

### 桌面应用

```bash
pip install pywebview
python3 desktop.py
```

### 打包 macOS DMG

```bash
pip install pyinstaller pywebview
pyinstaller ModBox.spec

# 生成 DMG 安装包
cd dist
hdiutil create -volname "ModBox" -srcfolder "MOD BOX.app" -ov -format UDZO "ModBox.dmg"
```

## 项目结构

```
ModBox/
  server.py          # 后端服务：文件服务、SQLite 存储、3MF 预处理
  index.html         # 单页前端（HTML/CSS/JS + Three.js 3D 渲染）
  desktop.py         # pywebview macOS 原生窗口封装
  ModBox.spec        # PyInstaller 打包配置
  assets/            # JavaScript 第三方库（Three.js 等）
```

## 数据存储

- **模型与元数据** — `~/.modbox/data/modbox.db`（SQLite）
- **缩略图与几何体缓存** — `~/.modbox/data/thumbs.db`（独立 SQLite，WAL 模式无锁冲突）
- **模型文件** — `~/.modbox/data/files/{sha256}.{ext}`（内容寻址存储）
- 可通过 `config.json` 自定义数据目录

## 系统架构

### 三层缓存

1. **内存缓存** — `THUMBS`（缩略图 URL）、`FILE_STORE`（文件 Blob）、`_3MF_OBJ_CACHE`（解析后的 Three.js 对象）
2. **IndexedDB** — 浏览器持久化，会话间共享
3. **SQLite 服务端** — 磁盘持久化，应用重启后仍可用

### 几何体缓存流程

```
上传 3MF → 服务端保存文件 → 后台线程解析几何体
  → 提取顶点/三角面 → 序列化为二进制 → 存入 geom_v2 表
  → 前端请求 /api/geom-bin/{id} → 返回二进制 → 解析为 Three.js 对象 → 秒开
  → 缓存未就绪时 → Worker 回退解析（无重试等待）
```

### 内容寻址

文件通过 SHA256 哈希命名，存储在 `files/{hash}.{ext}`。相同内容的文件不会重复存储。模型表通过 `file_hash` 列引用文件。重命名或重新编号不会丢失文件引用。

## 依赖

- Python 3.9+
- [pywebview](https://github.com/r0x0r/pywebview)（桌面应用需要）
- [PyInstaller](https://github.com/pyinstaller/pyinstaller)（打包需要）
- Three.js、JSZip（已包含在 assets/ 中）

## 许可

MIT License — 详见 [LICENSE](LICENSE)
