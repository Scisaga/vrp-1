# vrp-1 多城市多行业场景矩阵与求解验证

在 `vrp-1` 生成一批由国内城市路网和行业流程共同定义的调度场景，实际运行原生求解器。找出时间窗、工单依赖、资源资质、容量和执行承诺共同作用时的可行性与搜索瓶颈。交付冻结请求、独立验分结果和复跑入口，供原生回归与 `vrp-2` 后续实验使用。

## 1. 工程入口

先读取仓库指令、当前工作树和实际契约。复用 `vrp-geo` 或现有路网准备流程构造矩阵，用原生 protobuf `SolveRequest` 保存问题和起点方案，并使用 `vrp-model` 与 `vrp-cli` 编译和求解。需要补齐的点位查询、场景生成、批跑和导出放在内核之外。评分沿用输入声明的 `hard → medium → soft` 优先级。 [仓库指令](../AGENTS.md) · [架构](architecture.md) · [引擎契约](../proto/vrp/engine/v1/engine.proto) · [评分语义](constraints-v2.md)

## 2. 首批场景矩阵

先用 32–64 张业务工单、6–12 个资源验证各行业的生成、冻结、验分和求解，再按 **4 城 × 4 行业 × 3 个版本，共 48 个主评测冻结请求**运行市域案例。每份请求覆盖一个城市、一个行业、一个工作日，默认 800–900 张业务工单、88–120 个资源、6–8 个仓或出勤基地、10–16 个服务组团。远端组团可使用本地基地，交界组团保留跨区调度。每个城市与行业组合生成一个场景根，同根三个版本共享点位、资源 ID 和业务模板。总工单含执行投影生成的装卸辅助站计入 1000 单上限，总资源控制在 200 以内。

| 城市 | 市域选点范围与道路差异 |
| --- | --- |
| 上海 | 浦西中心城区、宝山吴淞、嘉定、青浦、松江、奉贤、浦东外高桥和金桥、临港、金山、崇明。覆盖密集门店、浦东浦西通达和外围新城，崇明配置本地资源。 [上海市城市总体规划](https://www.shanghai.gov.cn/newshanghai/xxgkfj/2035001.pdf) |
| 重庆 | 渝中、渝北空港、江北果园港、沙坪坝、九龙坡、南岸茶园、巴南、北碚、璧山、江津，以及万州和黔江。主城场景安排跨江协作，远端组团配置本地基地。 [重庆市国土空间总体规划](https://admin.cq.gov.cn/zwgk/zfxxgkzl/fdzdgknr/ghxx/gtkjgh/202406/t20240618_13606059.html) |
| 成都 | 中心城、高新南区、双流、新都、青白江、龙泉驿、温江、郫都、都江堰、天府新区和简阳。覆盖城郊仓配带、园区和外围新城。 [成都区县空间规划](https://www.sc.gov.cn/10462/zfwjts/2024/11/7/750e8287ad204ef19c686d08341ce622/files/%E5%B7%9D%E5%BA%9C%E5%87%BD269%E5%8F%B7%E5%85%AC%E5%BC%80%E7%89%88.pdf) |
| 广州 | 荔湾、越秀、天河、海珠、白云江高、花都、从化、黄埔、增城新塘、番禺、南沙。按锁定的城市范围和模板生成整城留出样本。 [广州市国土空间总体规划](https://ghzyj.gz.gov.cn/xwzx/gzdt/content/post_9902879.html) |

| 行业 | 单城单日默认规模 | 工单流转与主要约束 |
| --- | ---: | --- |
| 连锁商超门店配送 | 900 单、100 车 | 配送 720 单，周转箱回收 180 单。部分门店可由两个有库存的仓出货，其他订单保留实际仓归属。同车先送后收，组合车型容量、收货预约、回仓班次及原指派。 |
| 生鲜冷链城市配送 | 840 单、100 个资源，含 76 辆配送车 | 120 批，每批有查验、备货、放行各一单及四个末端。查验和备货结束后放行，放行和该批末端须同车。组合冷藏资质、班次和两维容量，同车关系随批次成组调整。 |
| 园区设备现场维保 | 800 单、120 个资源，含 48 名技师、32 辆备件车和 40 个预检／验收资源 | 200 组预检、送备件、维修、验收。预检与备件送达可并行，二者完成后由合格技师维修，最后验收。高资质技师可在相邻园区共享，调整其路线会影响跨资源等待。 |
| 家电送装与旧件回收 | 840 单、88 个车组 | 280 组配送、安装、取回旧件。部分订单同组送装收旧，部分允许配送与安装分工。组合硬预约、专门安装技能、两维回收容量和路线终点的回收关闭时间。 |

行业模板应标记流程依据和模拟参数。把公开地点用于站点选样，工单量、预约、服务时长、资质和需求量由模板生成。可参考分时门店配送、多温共配和送新收旧的公开业务做法。车型通行或特定资质要求如作为现实规则纳入，记录有效来源及适用条件。 [商贸物流行动计划](https://www.mofcom.gov.cn/ghjh/art/2021/art_f6e5402570b2422fa0abcdfeace7dc96.html) · [冷链物流发展规划](https://app.www.gov.cn/govdata/gov/202112/12/479280/article.html) · [家电送新收旧](https://www.mofcom.gov.cn/zwgk/zcfb/art/2025/art_fca1a108eea64d0a858c6d6136455d45.html)

- **基础可行版**保留市域范围、规模和行业角色，选择时窗较宽、资源有余量的短链。
- **组合可行版**让两类以上约束在同一组工单上联动。目标为 15%–25% 的业务单可由两个及以上合理的资源池承接，并让部分关键工单竞争 30–60 分钟的硬预约窗。记录实际比例及可用资源池。用技能表达可服务组团，用网点归属表达真实库存来源。全批覆盖线性链、一项完成后并行分支、多个前置全部完成后汇合，以及跨资源时序与显式同车关联并存。
- **临界可行版**在同一规模上收紧一个明确约束，例如关键开工只留 5–10 分钟余量，或减少一名可共享的高资质资源。记录收紧项、实际余量，并复核参考方案仍达标。
- 另做 4 个有明确不可行证据的控制请求，每个行业至少 1 个。例如，唯一可提供硬性资质的资源在班次与预约窗约束下无法完成服务。每城再从一个组合版派生一份在途冻结快照，保留已完成前置的实际结束时间、载荷、锁定前缀或时间承诺。
- 每城把冷链基础版和组合版各复制一份，使用同一地点的几何估算矩阵。与其城市路网版本形成 2×2 配对，地点、业务权重、时间窗和起点方案保持配对一致，核对各版的可行证据。以上默认共生成 64 个冻结请求。辅助对照在清单中关联主评测场景，并记录各自的可行性证据。

用 `precedences` 表达工单前置时序，启用 `ref_ticket_after_dep_ticket` 的 hard 权重。多前置为 AND，支持跨资源。工单资质通过 `qualification_required` 与资源的 `qualification_levels` 匹配，显式设置 `agent_qualification_levels_match_ticket` 为 `hard=1, medium=0, soft=0`。必须同车或由同一技师服务的工单对写入 `related_pairs`，显式设置 `relation_tickets_same_agent` 为 `hard=1, medium=0, soft=0`。这些同车要求只作用于声明的关联对。物理装货前置用现有执行投影和实际载荷表达。保存实际启用的权重，用分项违例样本验证每种约束确实生效。

`latest_start` 是最晚开工，`latest_end` 是最晚完工，资源的 `end_time` 是路线回到终点的最晚时刻。业务要求必须准时开工、完工或回仓时，分别把 `ticket_start_service_time_match_expected`、`service_finished_after_max_end_time` 或 `agent_shift_overtime` 显式设为 hard。启用完工期限时为其他工单填约定的宽松上界。不可行证明使用冻结请求中的同一组权重。 [时窗与班次评分](constraints-v2.md#2-约束列表)

容量和需求使用契约声明的整数单位。原指派偏好、固定指派和已承诺的执行前缀各自使用对应字段。

所有本批次请求显式设置 `ticket_unassigned` 为 `hard=1, medium=0, soft=0`。每张剩余未派业务单扣 1 hard，已完成工单和装卸辅助站沿用引擎对未派匹配量的口径。保存分项中的未派 hard 罚分和其他 hard 罚分。

## 3. 地点与有向路网

默认在上述组团用固定 Geofabrik／OSM 快照选可驾车进出的公开入口、仓配设施和道路停靠点，模拟场景使用匿名站点 ID。点表记录站点角色、坐标系、来源、吸附和验证方式。经核对配额与结果留存权限后，可用本地高德 Web 服务 Key 小批补充公开点位。Key 只从本地配置读取，请求在进程内构造，日志仅记查询范围、接口状态和调用量。 [Geofabrik 中国分区](https://download.geofabrik.de/asia/china/) · [高德 POI 搜索](https://lbs.amap.com/api/webservice/guide/api/newpoisearch) · [高德开放平台服务协议](https://lbs.amap.com/pages/terms)

道路成本优先复用 `vrp-1` 的 Geofabrik／OSM 路网准备。高德距离测量或路径规划可用于抽查时距，或在授权覆盖留存与派生用途时作为固定矩阵来源。遇到 Key 未开通、配额不足或留存权限不明，改用允许复跑的开放路网站点和矩阵。固定路网版本或采样时段、交通策略、坐标系与车型配置。高德点位与 OSM 路网联用时，按已核对的坐标系转换后再吸附到道路。道路速度模型的结果按估算来源标记。 [路网与矩阵准备](geo-tasks.md) · [高德距离测量](https://lbs.amap.com/api/webservice/guide/api/direction) · [OpenStreetMap 许可](https://www.openstreetmap.org/copyright)

矩阵按地点下标保存**有向**秒数和米数，明确来源、覆盖率、吸附异常与缺边处理。检查矩阵尺寸、对角线、时间与距离对齐、资源矩阵引用和不可达标记。估算边和真实不可达边用契约规定的不同标记。普通驾车结果仅用于其适用车型。混合来源场景记录各类边比例，保留足够的纯路网案例用于配对结论。

**排班余量**是引擎推算到达、开工、完工与回程时，对估算行驶秒数加的比例。`MODEL` 路网估算默认加 10%，`FALLBACK` 几何估算默认加 20%，`EXACT` 和 `CACHED` 边加 0%。每条边的排班时长按 `ceil(原始秒数 × (1000 + 余量千分比) / 1000)` 计算。矩阵保存原始秒数，行驶时间成本也按原始秒数计。 [排班余量](constraints-v2.md#1-通用规则)

**路网与几何配对一律加 10%。** 两个版本都显式设置 `estimate_buffer.model_permille=100` 和 `estimate_buffer.fallback_permille=100`，路网边标 `MODEL`，几何边标 `FALLBACK`。保持工单时窗、班次和起点方案一致，复跑参考方案确认两边的可行性。这样两版排班差异来自路程估算。该配对使用的 `estimate_buffer` 随冻结请求归档，其余场景记录各自的有效余量。其他场景使用 `EXACT` 或 `CACHED` 的边时，按 0% 余量记录。

## 4. 可行性证据与实际求解

1. 为可行版构造参考路线并保存于私有证据目录。通过 `validate_ready_matrices`、原生编译和 `vrp_core::oracle::evaluate` 核对全部剩余业务单已派、hard 为零，以及容量、可达、依赖和执行边界。每个组合用例保存一份按区派工的可行路线和一份经成组调整或重排的更优可行路线，记录分数、用车、行驶和承诺。有代表性的案例在中分、用车与承诺一致时行驶时间至少降低 5%。主评测使用空方案、真实部分计划或在途投影起步。作为独立诊断起点时标记使用的证据方案。抽查工单、资源和地点同步重排时，矩阵、依赖、执行前缀与评分一致。
2. 用原生 **Candidate** 实际跑每个有效的冻结请求。CLI 对应 `--search nearest`。默认单线程，使用 271、503、907 三个配对种子。同一输入跑 **2000 ms 和 5000 ms** 两档完整请求预算，固定引擎修订和硬件。对已知可行却未达标的代表案例追加 30 秒诊断，记录落在约束、候选还是搜索预算上的瓶颈。
3. 每次保存起点评分、终局 `hard/medium/soft`、已派与未派、约束分项、停止原因、首次达标和返回时间。首次达标取实际观测到达标方案的时刻，无法确认时记为缺失或注明可证上界。用独立评分复核终局。
4. 将有证明的不可行、仍待判断的未达标和输入不合法按证据记录。不可行控制预先证明最低未派数。通过条件是截止前返回、独立复核通过、未派数达到证明下界、其他 hard 罚分为零。此时总 hard 等于未派业务单数的负值。选至少三个代表实例复现具体症状，覆盖跨路线等待传播、紧窗与资质联动，以及未派或锁定约束，给出可复跑的工单和路线级证据。在同起点、种子和预算下用 `--search baseline` 对照近邻候选，并报告与已知可行改进的差距。

### 完整请求计时

- 用单调墙钟 `std::time::Instant`。起点 `t0` 是已启动的批跑进程即将读取单个冻结请求的时刻。终点是方案完成独立全量验分和交付检查、结果编码完毕可返回的时刻。计入请求读取与解码、矩阵就绪校验、编译、候选预处理与构造、搜索、末段复核与结果编码。提前准备点位与路网、实验进程启动与预热、事后归档和制表各自记录时间。冻结场景的业务时钟固定在快照时刻。
- 截止时间为 `t0 + B`，`B` 为 2000 ms 或 5000 ms。在独立冒烟样本上测量引擎搜索结束至结果可返回的耗时，含全量验分和编码。取该段 P95 向上取整为复核预留 `R`，批跑前固定并记录。进入引擎时，搜索配额为 `floor_ms(截止时间 − 当前时刻 − R)`。剩余不足 1 ms 时结束本次请求并记录预算用尽。截止前返回且全派、hard 为零、复核通过才记为按时交付。记录实测总时间、搜索配额、各阶段和超时量。
- CLI 的 `--time-limit-ms` 和 `SolveStats.elapsed_ms` 对应引擎求解段，包含 Candidate 预处理和搜索。完整请求墙钟由批跑入口计量。下列冒烟命令展示引擎参数，正式批跑传入按截止时间算出的剩余配额。 [CLI 与计时](../README.md#offline-solving-and-benchmarks)

单例 CLI 冒烟示例。先将待测请求保存到下列位置，Windows 可直接使用已构建的 `vrp.exe`。

```bash
cargo run --release -p vrp-cli -- solve corpus/city-industry-matrix/case.pb corpus/city-industry-matrix/result.pb --search nearest --threads 1 --seed 271 --time-limit-ms 2000
```

## 5. 在途采用与版本证据

在隔离的 `REPLAY` 运营场景中，关闭自动采用，使用原生执行投影和采用入口。保存求解任务 `job_id`、业务场景 `ScenarioRef.version`、冻结请求哈希，以及任务 `ExecutionBasis` 中的 `execution_version`、`plan_version` 和业务时刻 `at`。采用时保存服务实际读取的执行状态或可复核快照摘要、最新业务场景版本、`Operation.revision`、`Operation.execution_version`、当前生效方案版本和业务时刻。对应记录采用请求的 `expected_revision`、`expected_plan_version` 和 `job_id`，采用结果、拒绝原因，以及采用后 `PublishedPlan.version` 和 `execution_version`。采用复核按最新位置和时刻重投影、验分并检查承诺，测试始终使用 `accept_business_violations=false`。 [执行与采用](realtime-planning.md) · [版本与采用契约](../proto/vrp/app/v1/app.proto)

- **当前版本可采用。** 实际提交满足交付条件的候选。检查采用结果与最新快照一致，生效计划指向该 `job_id`，并保存前后版本。
- **过期候选被拒。** 用另一条回放分支先完成候选，再注入工单、货物或资源可用性变化，使 `execution_version` 递增。用最新的 `expected_revision` 和 `expected_plan_version` 提交旧 `job_id`，验证服务因候选依据过期拒绝，且该尝试没有发布新计划。回放记录保留推进版本的事件和冲突结果。

采用试验从回放客户端发起服务端 `/replan` 开始，到 `/adopt` 返回结束。记录候选准备、返回、采用调用和采用结果时间，计入服务投影、排队、复核与采用事务。回放用模拟业务时刻推进外生事件，计算耗时仍用单调墙钟。

## 6. 交付与验收

交付可以重复执行的生成和批跑入口、默认配置，以及一次真实运行的报告。先锁定场景清单再批跑。每档主交付率以 48 个请求 × 3 个种子，共 144 次计划运行为分母。不可行控制、在途采用和几何对照分别给出实际覆盖与通过条件。以城市、行业与场景根汇总结果，同一根的变体、在途快照和所有种子归同一组。广州整城留出，训练和调参使用其余城市。

| 产物 | 最少包含 |
| --- | --- |
| 场景清单 | 城市、片区、行业、版本、场景根、依赖形态、约束等级、规模、种子、位置与矩阵来源、有效排班余量、矩阵和请求哈希、可行性证据状态、后续学习划分。 |
| 冻结用例与证据 | 原生 `SolveRequest`、结果、可行方案与优化收益或不可行证明、每次求解记录与独立复核。关联城市路网与几何对照、在途派生版本。 |
| 在途采用证据 | 决策时快照与候选版本、采用时快照与预期版本、推进版本的事件、接受或拒绝结果、生效方案版本和计时。 |
| 汇总报告 | 实际生成和求解数量、覆盖矩阵、2000 ms 与 5000 ms 交付率、完整请求和阶段延迟、各级分数、失败原因、代表案例与复跑命令。 |
| 交接给 `vrp-2` | 可复用的冻结请求与划分清单、引擎修订、原生基线及所需读取方式。结合实测指出下一步优先研究的依赖表示、局部修复或联合候选。 |

精确点位、矩阵、原始响应、求解轨迹和报表原件放在忽略的 `corpus/city-industry-matrix/` 或已有私有存储。仓库里的文档与示例使用去标识内容。说明生成、验分和批跑的真实命令与结果，检查相对链接与 `git diff --check`。遇到可恢复的数据或调用问题，先切换可用数据源、完成可跑组合，并在最终覆盖表标出实际缺口。

## 7. 本地复跑入口

[默认配置](../benchmarks/city_industry.json)给出各城组团中心、基地、生成种子和正式运行参数。[路网采样](../crates/vrp-geo/examples/city_industry_points.rs)从固定 PBF 选匿名道路停靠点并计算有向矩阵。生成器保留与同一锚点双向可达的样本，冻结请求使用这些已验证的道路边。路网包的内容哈希、数据时刻和路图指纹保存在清单。

```powershell
cargo build --release -p vrp-geo --example city_industry_points
cargo build --release -p vrp-cli --bin vrp-bench-adapter
cargo build --release -p vrp-server

$root = 'corpus/city-industry-matrix'
New-Item -ItemType Directory -Force -Path "$root/maps","$root/roads" | Out-Null
$regions = @{shanghai='shanghai'; chongqing='chongqing'; chengdu='sichuan'; guangzhou='guangdong'}
foreach ($city in ('shanghai','chongqing','chengdu','guangzhou')) {
    $region = $regions[$city]
    $pbf = "$root/maps/$region.osm.pbf"
    if (-not (Test-Path -LiteralPath $pbf)) {
        curl.exe -fLsS -o "$pbf.part" "https://download.geofabrik.de/asia/china/$region-latest.osm.pbf"
        if ($LASTEXITCODE -ne 0) { throw "下载失败 $region" }
        Move-Item -LiteralPath "$pbf.part" -Destination $pbf
    }
    if (-not (Test-Path -LiteralPath "$root/roads/$city")) {
        ./target/release/examples/city_industry_points.exe $pbf benchmarks/city_industry.json $city 76 "$root/roads/$city"
        if ($LASTEXITCODE -ne 0) { throw "矩阵准备失败 $city" }
    }
}

python benchmarks/city_industry.py prepare --smoke --output "$root/pilot"
python benchmarks/city_industry.py run "$root/pilot" --reserve-ms 15 --budgets 250
python benchmarks/city_industry.py report "$root/pilot"

python benchmarks/city_industry.py prepare --output "$root/campaign"
# 把 R 设为独立校准报告的 post_search_p95_ms，未派计 hard 的首轮校准为 2 ms。
python benchmarks/city_industry.py run "$root/campaign" --reserve-ms 2
python benchmarks/city_industry_replay.py "$root/campaign"
python benchmarks/city_industry.py report "$root/campaign"
```

生成入口在新目录内保存清单、原生请求、参考路线、oracle 结果及同轮评测二进制。评分权重变更时重新冻结请求并新建批次，旧批次的结果保留原请求指纹。可用 `--cities` 选择城市，`--smoke` 生成上海的四行业小样。批跑可用 `--cases`、`--budgets` 和 `--seeds` 选子集，重跑沿用相同复核预留并跳过已有终态。`--repeat` 新建一次尝试并保留旧记录。离线在途快照根据参考路线构造合成执行事实。服务回放入口使用独立的本机数据目录运行原生投影和采用，从市域基础版模拟仓内装货、实际完成前置及路线承诺，保存当前版本和过期版本各自的采用证据。
