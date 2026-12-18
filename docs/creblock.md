# CreBlock · 积木工厂

一切素材皆可独立复用，一切组合皆可再次拆分。

当前产品定义见 [M0 产品设计基线](creblock-m0.md)及 [M0 文案分层与创意聚合](creblock-m0-copy.md)。独立页面入口为 /creblock.html。

## 初版（历史记录）
A-Brain 默认工作区的一级入口为 /?view=creblock。仅回环请求可用，沿用访问令牌。Mac 数据位于 ~/Library/Application Support/CreBlock/blocks.sqlite3。独立 SQLite 保存文本和媒体引用，原视频库只读。blocks 保存不可变内容与收藏标志，parts 按序引用已有节点，允许同一块多次出现。拆分到工作台只生成草稿，保存产生新 ID。三组校准记录来自已有时间轴，未经完整实听，不能直接用于发布。

## 数据安全
仅新版 API 运行期间启动检查，启动时及每 900 秒尝试。硬盘离线跳过，重连后下一轮补查。同日无变化不新建。手动备份强制生成。路径为 /Volumes/Elements/AI-video-agent-material/CreBlock/08_Backups/Database。每个 ZIP 有数据库一致性快照、部分应用源代码与项目内 Skill、SHA256 清单。仅校验成功后改名。没有包含媒体原件、其他业务数据库、环境密钥或完整系统环境。超过保留窗口的快照移入 Archive，仍占用硬盘空间。备份未加密，请保管好硬盘。

恢复演练在仓库目录用 .venv/bin/python 运行以下代码，输出到不存在的新文件。核对后再安排停机切换，保留旧库。
```python
from app.creblock import BACKUPS, verify, Path
print(verify(max(BACKUPS.glob('cb-*.zip')), Path('recovered.sqlite3')))
```

## 路线与验收
- Phase 0 已有模型、组合草稿、磁盘状态及回读验证。支持历史版本关联、组合顺序锁定、按周期归档、周检、月度恢复演练与独立恢复。详见 [进度记录](creblock-progress.md)。
- Phase 1 已有 Skill 与三段待核样例。待完成原声逐句核对、独立评分和对比测评校准。缺证不得填满分。
- Phase 2 已有搜索、收藏、拆分和另存组合。后续做原片联动、多维筛选、评分及 48 条逐条复审。
- Phase 3 预算确认后测试原生音轨覆盖、整段配音对口型、关键句与旁白。
- Phase 4–7 依次接入达人与声音、秒级分镜、剪辑质检、批量生产与效果反馈。颜色通常允许变化，功能证明必须匹配商品。音频控制时间轴，默认每 1–2 秒出现有效变化。
