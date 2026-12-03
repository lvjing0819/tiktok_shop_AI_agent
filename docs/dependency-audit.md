# 依赖审计

本流程只检查已知漏洞、锁文件与清单一致性；不更改业务代码、自动升级依赖、运行应用、读取.env或调用TikTok。报告不是“所有依赖都没有恶意”的证明，不代替代码审查、镜像签名或运行时隔离。

## 覆盖与失败规则

| 对象 | 方法 | 阻断规则 |
| --- | --- | --- |
| 后端及网关 | pip-audit扫描requirements.lock中的全部固定版本，不安装/导入被审计包 | 任一已知漏洞；包被跳过、版本不存在、覆盖不完整或网络失败均为未完成 |
| 前端及构建依赖 | npm audit读取package-lock，包括dev依赖，不运行安装脚本 | 任一已报告漏洞；服务错误或未知报告格式均为未完成 |
| 沙箱基础镜像与镜像内包 | 从Dockerfile、worker.py的临时最小上下文构建，记录实际image ID，导出tar扫描 | HIGH/CRITICAL，包括暂无修复的漏洞；构建/数据库更新/扫描失败均为未完成 |

Python只允许唯一的name==version锁条目，拒绝VCS、可编辑安装和任意索引配置。当前requirements.txt简单数值版本范围必须与锁一致；新增依赖、复杂范围或环境标记需要人工审核适配，不静默跳过。npm清单与lock根依赖必须一致，链接依赖暂不支持。扫描依赖图以已审核的完整lock为准；不声称只靠锁文件语法就能证明所有传递依赖都已列齐。

Python扫描器放在独立工具环境，顶层版本固定pip-audit 2.10.1；不把扫描器加入运行环境依赖。扫描器的传递依赖未在本轮做完整哈希锁定。当前业务requirements.lock仍不是哈希锁，基础镜像仍使用原Dockerfile标签；本轮没有把漏洞审计描述成已经实现全部来源/完整性验证。

扫描器不继承APP_TOKEN、平台令牌、模型密钥、GitHub令牌等环境变量；不加载应用配置。npm使用临时空配置及临时缓存，固定公共registry，不安装依赖，不执行npm audit fix。外部漏洞服务接收依赖名称/版本等元数据，不发送经营数据或文件正文；未来私有依赖需要另行评估registry与元数据外发。

## 镜像扫描器自身

使用官方GHCR的Trivy 0.76.2镜像，固定摘要：

    ghcr.io/aquasecurity/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb

摘要于2026-11-30对照[官方包版本页](https://github.com/aquasecurity/trivy/pkgs/container/trivy/versions?filters%5Bversion_type%5D=tagged)核对。避开可移动的trivy-action/setup-trivy引用；官方曾披露[2026年3月的供应链事件](https://github.com/aquasecurity/trivy/discussions/10425)。固定摘要保证内容身份，不等于已经验证发布者签名或证明程序没有恶意。

扫描器容器仅挂载已导出镜像tar的只读文件，不挂载Docker socket、源码目录、数据库或密钥。不直接运行被扫描的沙箱镜像。扫描器需要联网更新漏洞数据库，使用非root、只读根、移除额外能力及禁止提权；上限3GiB内存/不额外swap、2核CPU、64进程线程，缓存放有界2GiB临时空间。限额是初始值，和Agent沙箱额度相互独立。结束或超时强制移除本次随机命名的扫描器容器，清理未确认不判通过；不触碰其他业务容器。

## 本地运行

先在独立环境安装扫描器（需要可访问PyPI），不修改项目.venv：

```sh
python3 -m venv /tmp/shop-dependency-audit
/tmp/shop-dependency-audit/bin/python -m pip --isolated install --only-binary=:all: --index-url https://pypi.org/simple -r scripts/audit-requirements.txt
/tmp/shop-dependency-audit/bin/python scripts/dependency_audit.py --targets python,npm
```

仅检查锁文件结构和清单一致性，不查询漏洞库：

```sh
python3 scripts/dependency_audit.py --check-locks
```

该命令输出vulnerability_scan=not_run，不能当作漏洞扫描通过。

镜像审计需要Docker已启动（不会自动启动或安装Docker），也会联网拉取基础镜像和固定扫描器镜像：

```sh
python3 scripts/dependency_audit.py --targets image
```

默认不指定targets会执行三项。报告写到audit-reports/（已忽略，不上传业务仓库）：summary.json记录时间、输入校验和、各项状态、漏洞与修复版本；成功获得的原始报告另存python.json、npm.json、image.json。新扫描前移除该对象的旧报告，避免把旧成功当本次结果。扫描期间输入变化则本次失效。退出码0=请求的项目全部通过，1=发现漏洞，2=检查未完成；不能把2当作没有漏洞。

## GitHub自动检查

.github/workflows/dependency-audit.yml配置：相关依赖/沙箱/审计代码的PR、main推送、v*标签、手动触发，以及每周一北京时间10:23扫描。GitHub可能延迟定时任务，仓库长期无活动或Actions被禁用也可能停用计划。**文件上传到仓库默认分支且Actions启用后才会自动运行，本地新增文件不代表云端扫描已启用。**

GitHub任务使用contents:read，checkout不保留仓库凭据，不使用pull_request_target，不注入生产secret；只使用固定提交SHA的官方checkout/upload-artifact动作。扫描器安装失败或审计失败都使检查失败，报告作为Actions artifact保留14天。两个任务独立运行，Python/npm问题不跳过镜像检查。

当前未配置仓库保护规则或生产发布工作流；“检查失败”不等于已经强制禁止合并/发布。需要在仓库规则中将Dependency audit的dependencies、image检查设为必需状态，并让未来部署流程依赖成功结果，才能形成强制门禁。本轮不替用户改仓库规则。

新增或升级依赖时，审核包名和官方来源（防仿冒名称）、锁文件变化、传递依赖变化及安装脚本/native扩展；修复应在单独变更中做兼容测试，重新审计。镜像标签发生变化时以新报告的实际image ID为准；旧报告不能证明以后重建的不同镜像安全。定期审核扫描器版本和SHA/摘要，不能永久冻结而不更新。

## 当前验证状态

离线策略回归覆盖漏洞、跳过包、网络/工具错误、旧报告失效、清单不一致、输入变化、最小构建上下文和扫描器超时回收。运行方式：

```sh
python3 -m unittest discover -s tests -p test_dependency_audit.py
```

本机尝试执行真实审计时，Python扫描器尚未安装、npm无法访问漏洞服务、Docker未找到，因此三项均为error、退出2，没有生成“无漏洞”结论。CI尚未在GitHub执行；不能把策略测试或锁文件检查当作真实漏洞审计通过。

工具依据：[pip-audit官方用法](https://github.com/pypa/pip-audit)、[npm audit官方用法](https://docs.npmjs.com/cli/v11/commands/npm-audit/)、[Trivy镜像扫描](https://trivy.dev/docs/latest/target/container_image/)。
