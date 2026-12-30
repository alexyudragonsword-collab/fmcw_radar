# 使用说明

## 配置

一个 YAML 一个雷达(`configs/*.yaml`),字段与默认值在 `src/fmcw_radar/config/schema.py`,每个字段的表单声明在 `config/form.py`。
留空(`null` / 不写)的前端、LO 噪声、氧气、RCS 字段按频段从 `src/fmcw_radar/data/sources.yaml` 取,带来源标签;写了就是配置自己的主张。
`frontend.p1db_oob_dbm`(高通之前的输入压缩点,泄漏碰到的)与 `frontend.p1db_inband_dbm`(带内,回波碰到的;留空时随 `rx_gain_db` 每 dB 降 1 dB,`cfg.p1db_inband()`)是两个字段;0.2.7 及以前的 `frontend.p1db_dbm` 没有了。
`frontend.compression`(默认 true)让这两个点在两个引擎里都是 Rapp 限幅(膝部 `frontend.rx_rapp_p`,留空取来源表的数:60 GHz 档 1.618,拟合自实测的接收机压缩曲线,`derived`;77 GHz 档仍是占位 2):泄漏驱动的增益压缩进统计引擎的 SNR,时域引擎逐样本过两级(`run_time(cfg, compress=False)` 单次关掉);`leakage_budget(cfg)` 的 `compression_*` 字段是它对回波、噪声、镜像的数。

```python
from fmcw_radar.config import load_config, apply_overrides, RadarConfig
cfg = load_config("configs/radar_60g_sensing.yaml", {"target.range_m": 8.0, "lo.dp_gain": 1.02})
cfg2 = apply_overrides(RadarConfig(), {"band.sweep_hz": 7e9, "band.center_hz": 60.5e9})
```

派生量:`cfg.slope_hz_per_s`、`range_resolution_m`(c/2B)、`max_range_m`(IF 带宽决定)、`velocity_resolution_mps`、`max_velocity_mps`(TDM 下除以 n_tx)、
`beat_hz(R)`、`doppler_hz(v)`、`tau_s(R)`。

里程碑 2 的段:`extra_targets`(目标列表,`cfg.targets` 把主目标排在前面)、`mimo.*`(`n_tx` / `n_rx` / 间距 / 元方向图 / 角窗 / `tdm_doppler_compensation` /
`coupling.{source, c1_db, calibrated, touchstone}`)、`leakage.*`(`enabled` / `isolation_db` / `path_delay_s` / 反射体)、`rx.hpf_corner_hz` / `rx.hpf_order`、`rx.blank_s`(每个 chirp 开头
blanking 的时长,0.2.1:距离窗按剩下的样本重配,`cfg.n_blank` 是样本数;预算里 `LeakageBudget.blank_recommended_s` 给推荐值)。
`configs/radar_60g_mimo.yaml` 把它们都打开了。

## 引擎

- `run_radar(cfg)` → `RadarResult(cfg, chirp, stat, time)`;`sim.engine` 选 `statistical` / `time` / `both`。
- `run_statistical(cfg, chirp=None)` → `StatResult`:`budget`(雷达方程逐行)、`snr_cell_db`、`pd`、`range_res_*`、`pn_floor{offset: (per bin, per cell)}`、
  `nonlinearity`、`chirp`、`extras["snr_cell_expected_db"]`(扣格点失配、带内相噪、拍频音相干损失后时域引擎该读到的数);
  里程碑 2:`targets`(每目标一行:电平、格点 SNR、最强他者的裙边、`masked`;0.2.40 起还有 `velocity_map_mps` / `doppler_folds`(超出 ±v_max 的速度在图上读到哪、折了几次;`doppler_hz` 是不折叠的 2v/λ)
  与 `range_walk_m` / `range_walk_cells`(一帧里走过的距离);0.2.41 起还有 `range_map_m`(峰在图上读到的距离)、`range_walk_loss_db`、`snr_cell_moving_db`、`pd_moving`——`snr_cell_db` / `pd` 仍是静止目标的,带走动的是后两个,遮挡判断按走动后的响应;0.2.42 起每行有 `cfar`——整张表都在图上时这个目标在 CA-CFAR 下的数:`pd_scene` / `snr_pd90_scene_db` / `scene_loss_db`(别的目标的载波相位任取、平均掉)、同名带 `_geometric` 的(相位按表里的距离)、`pd_scene_limit`(没有噪声时的上限)、`threshold_rise_db`;到不了 Pd 0.9 的是 null;MIMO 图上整个 `cfar` 是 null。`masked` 是"附近有更强的点"的提示,检测结论看 `cfar`;0.2.43 起相位平均带抽样误差 `pd_scene_se` / `pd_scene_limit_se` / `snr_pd90_scene_se_db`,`phase_draws` 是实际用的组数(256 起,误差高于 0.005 就加到最多 4096),`pd90_near_ceiling` 为真的行(能到 0.9 但上限低于 0.95)读上限、不读 dB——那个 dB 数挪半格能差十几 dB)、`angle`(孔径、波束宽、CRLB、TDM 偏差、互耦偏差、斜视;0.2.2 起还有本估计器的期望散布 `sigma_expected_deg` 与四个因子 `factor_*`)、`leakage`(`LeakageBudget`)、
  `cfar`(0.2.3:训练集有效格数、与被测格的相关、每格精确 Pfa、带内格数 / 独立观测数 / 每帧期望虚警格;0.2.4:`n_looks`、`pd_target`、`snr_pd90_db`、
  `cfar_loss_db`、`ghosts`(每个鬼目标的 SNR 与 Pd;0.2.31 起每行有滤波前的 `level_dbc`、图上的 `level_map_dbc`、所在处噪底 `floor_dbc`,SNR = 图上电平 − 所在处噪底)、`ghost_detections_per_frame`)。
  0.2.47:`pn_floor` 的第二列与下面几个每格的相噪底只算 LO 噪声里随 chirp 变的部分;`extras["pattern"]`(`share`、`stderr`、`chirps`、`noise`、`measured`)是量化在斜坡上逐 chirp 重复的份额,
  从逐周期运行里量(线性化 / 理想引擎、5 个 chirp 以下的帧不量,份额记 0),`extras["pn_cell_pattern_db"]` 是它让全图平均每格的底低了多少;`LOProfile.varying(share)` 是去掉这一份的剖面。
  0.2.31:`extras["snr_cell_local_db"]` 读目标邻域自己的相噪底(`extras["pn_cell_local_dbc"]`),全图平均的在 `pn_cell_mean_dbc`;`hpf_map_shift_db(cfg, range_m)` 给 IF 高通让某距离处的线相对目标峰多出来的 dB。
- `run_time(cfg, chirp=None, chirp_noise=None, noise=True, phase_noise=True, quantise=True, leakage=True, hpf=True)` → `TimeResult`(`chirp_noise`:
  逐周期引擎带噪声跑,环路在参考时刻上的记录由它带、TDC 抖动把量化打散、剖面只合成 DCO 在两个参考时刻之间做的事(0.2.46 起;此前是"fref/2 以上");缺省在 event 引擎且没有 `lo.profile` 文件时为真。
  `extras["lo_noise_split"]` 写明这一帧怎么分的):`rd_db`、轴、峰值位置、`snr_cell_db`、
  最后一个 chirp 的距离剖面与宽度、CFAR 检测;`extras["targets_found"]`(每目标 `(距离, 速度, 相对电平[, 角度])` 或 None)、`clipped_fraction`;
  MIMO 时 `frame` 是 (chirp, RX, 样本) 立方,`extras` 多 `angle_deg`、`angle_spectrum`、`snapshot`、`doppler_fine_hz`。开关只为一致性检查,config 里没有。
- `VirtualArray(cfg)`:`x_v`、`filled`、`snapshot(theta, doppler)`、`estimate(snapshot, doppler)`、`beamwidth_deg`、`crlb_sigma_deg`、`angle_error_budget(snr_chirp_db, theta, doppler)`、`coupling_bias_deg`、
  `tdm_bias_deg`、`sweep_squint`。`leakage_budget(cfg)` 与 `leakage_tones(cfg)`;0.2.34:`leakage_snr_loss_db(cfg)`(泄漏让格点 SNR 掉多少)、`isolation_for_snr_loss(cfg, loss_db=1.0)`(掉这么多所需的隔离)、
  `leakage_need(cfg)`(报告 `leakage` 里的那组:电平、压缩点与余量、SNR 损失、所需隔离与余量,以及不开高通时的同一组;路径时延带 `assumed` 标签);`cfar_pd_monte_carlo(snr_db, pfa, n_train, trials, swerling=0|1)`、
  `cfar_pd_swerling1`、`cfar_statistics(cfg)` / `cfar_statistics_2d(..., n_looks)` / `cfar_pd(snr_db, stats)` / `cfar_snr_for_pd`,以及 0.2.44 起的 `cfar_form(cfg)` / `cfar_form_2d(...)` → `CfarForm`(`coords(场)`、`pd(coords)`、`pd_by_inversion`:CFAR 判决式带上一个稳态的复数场;`cfar_pd_steady` 删了;`stats` 要由 `cfar_statistics_2d` 给,它带 `form_*` 几个键)(`processing.cfarstats`)、
  `scene_cfar(cfg)` → `(SceneCfar, 行号)`(`engine.statistical`;不传别的参数时就是报告里 `targets[].cfar` 的那张表——本振取 `frame_lo(cfg).rc_cell`、接收机按 `leakage_squeeze(cfg)` 压缩,0.2.49 起;`SceneCfar.row(i)`、`.pd(i, snr_db, "any" | "geometric" | "alone")`、`.monte_carlo(i, trials, seed, snr_db, phases="random" | "geometric", alone)` 返回检出次数与帧数)、
  `threshold_factor(n, pfa, n_looks)` / `ca_cfar_2d(..., n_looks)` / `cfar_window(shape, guard, train)`、`hpf_attenuation_db` / `apply_hpf`;`range_window(name, n, n_blank)` 是 blanking 后的距离窗(所有距离 FFT 与窗统计都走它)。
- `compliance_check(cfg)`(`fmcw_radar.link`)→ `ComplianceResult`:发射端对 47 CFR §15.255(c)(2)。`applies` / `why`、`tiers`(每档:`in_band`、`scenario`、`off_time`、
  `eirp_margin_db`、`min_frame_period_s` / `max_frame_rate_hz`、`usable`、`compliant`)、`governing`(能用的档里上限最高的)、`eirp_cap_dbm`、`verdict`、`readings`(条文没说的、本库怎么读的)。
  它读 `chirp.frame_period_s`(帧周期,默认 1/30 s,空 = 不声明;只有这个检查读它)和 `regulatory.scenario`(`indoor` / `outdoor` / `outdoor_fixed` / `vehicular` / `uav`,空 = 不声明)。
  帧比帧周期长的配置(`n_chirps` × PRI > 1/30 s)加载时报错:给它自己的帧周期,或写 `frame_period_s: null`。
  0.2.33:`check_emission(f_lo_hz, f_hi_hz, tx_power_dbm, tx_gain_dbi, on_intervals, *, number, ...)`(`fmcw_radar.link`)是同一套规则在显式参数上的入口,不读配置对象;
  `number` 是取限值的函数(键 `fcc15255.<档>.<字段>` → 带 `.value` / `.source` 的对象),`on_intervals` 是一帧里发射机开着的区间(`compliance.frame_intervals(n, on_s, pri_s)`)。
  `link/compliance.py` 加载时不导入本库的其它模块,可以单独拷走。
- `chirp_occupied_band(cfg, chirp=None)`、`occupied_band(freq_hz, outside_each_limit_pct)`(`fmcw_radar.link`,0.2.35):chirp 实际频率轨迹的 99 % 占用频段(47 CFR §2.1049)。
  报告的 `compliance.occupied_band` 给两条边、带宽、相对指令边的余量、过冲与越界时间;有空闲段时另给 `with_idle`。判定仍按指令扫频;
  每档多 `in_band_measured` / `bandwidth_ok_measured`。`check_emission(..., occupied_band_hz=(lo, hi))` 可以交进一个实测频段。
- `detection_range_m(cfg, snr_req_db, eirp_cap_dbm=None)`(`fmcw_radar.link`):一个 look 的 SNR 落到给定值的距离。报告的 `detection.range_at_pd` 给 Pd 0.9 的:
  `snr_limited_range_m`、`if_band_range_m`、`range_m`(取近的)、`limited_by`。
  `frontend.tx_backoff_db`(0.2.20):发射机从 `tx_power_dbm` 回退多少 dB,≥ 0;留空取频段的占位(60 GHz 档 1.5 dB = 12 + 3.5 − 14:单元天线 3.5 dBi 下回退到这一节 14 dBm 的上限,0.2.36 及以前天线占位 10 dBi 时是 8 dB;77 GHz 档 0)。
  链路预算、泄漏预算和这个检查都按 `tx_power_dbm − tx_backoff_db` 算(`cfg.tx_conducted_dbm()`);要满功率的雷达写 `tx_backoff_db: 0`。只改 `tx_power_dbm` 或 `tx_gain_dbi` 而不改回退量,回退仍是 1.5 dB,EIRP 跟着变
  (把天线写成 10 dBi 的子阵时回退要一起写成 8 dB:`configs/radar_60g_sensing_subarray.yaml` 就是默认配置加这三个字段,0.2.36 及以前的默认)。
  `frontend.nf_from`(0.2.38):`table`(默认)时留空的 `nf_db` 取手册表里的典型值 12 dB,任何增益都是它;`figure` 时取图 7-2 上 config 那一档增益的点(`rx_gain_db` 只能是 30 / 36 / 40 / 44 / 48 dB → NF 15.6 / 12.2 / 11.0 / 10.5 / 10.3 dB,不插值;77 GHz 档没有这张图,拒绝)。写了 `nf_db` 时开关不起作用。
  `configs/radar_60g_subarray_g36.yaml` 是子阵配置在 36 dB 增益、NF 读图;`_x10lo` 再换 ×10 LO,`_x10lo_leakage` 再开泄漏与 2 阶 200 kHz 高通(fmcw_radar#50)。
  `link_budget(cfg, eirp_cap_dbm=...)` 是 EIRP 取 `min(配置, 上限)` 的同一份预算;`run_statistical` 的结果带 `compliance`(字典)和 `budget_capped`,报表多一列与一节。
  57–71 GHz 之外(77 GHz 档)回答"不适用"。
- `ChirpEngine(cfg).run(noise=False, n_chirps=None)` → `ChirpResult`:`f_err_dco_hz` 整帧曲线、`ramp(k)` / `ramp_carrier(k)`、`metrics(k)`
  (峰值、RMS、底、建立时间)、`dp_cal_passes` / `dp_cal_trace`、`ui_per_ref_cycle_p99` / `dco_dev_frac_p99`(斜坡的两个描述量:每参考周期相位推进、DCO 偏离标称的比例)、`vouches_for_spurs`;`run(noise=True, seed=…)` 时 `noise`、`osc_phase_dco_rad`、
  `lo_noise_in_curve`(all / quantisation / none / unverified)。`noisy_chirp(cfg, seed, n_chirps)` 是带缓存的 noise=True 运行;`coherent_spurs(cfg, chirp)`
  (`engine.statistical`)在它上面找一帧里相干的杂散。`lo.tdc_jitter_s`(TDC 抖动,None → 占位 1 ps)。
  `lo.tdc_dither_lsb`(扣除式 TDC dither 的宽度,单位 LSB,默认 0 = 关;`lo.tdc_dither_gain_error` 是它的 DTC 增益误差):开了以后量化不再随斜坡重复,
  鬼目标消失而相噪电平不变;`configs/radar_60g_dither.yaml` 是开 1 LSB 的例子。chirp 用 1 LSB 就够,要让停泊段(CW、`chirp.idle_s`)也能用线性剖面取 3 LSB。
- `RangeCorrelation(profile, tau)`:`residual_psd(f)`、`sidelobe_dbc(offset_hz, enbw_hz)`、`synthesize_residual(n, fs, rng)`、`measured_residual_psd`。
- `parked_lo(cfg)`(`fmcw_radar.lo`):LO 停着不扫时线性剖面是否还成立(TDC 死区;载波处与斜坡起点分开判),报表相噪一节下的那段话的来源。
- `LOProfile.from_config(cfg)`:`psd(f)` / `l_dbc(f)` 在载波处;`components`(ref / dco / tdc_quant / dco_quant / tdc_jitter 分项)、`without(*names)`、`above(f)`;`lo.profile` 指向 pll_simulator 剖面文件时按 (DCO/f0)² N² 缩放;文件带 `components` 时按它拆分,不带时在 event 引擎下加上 chirp 发生器的两项量化(`file` / `tdc_quant` / `dco_quant`),ideal 引擎下原样。
  `configs/radar_60g_x10lo.yaml` 是同一个雷达换成 mmw60_trx 的 ×10 LO(vendored 的 `pllsim_wu19_x10_60p48g_floor150.yaml`)。

## 图形界面

```bash
fmcw-gui                 # 本地服务 + 应用窗口(找不到 Chromium 系浏览器就开默认浏览器;FMCW_BROWSER 指定)
fmcw-gui --tab           # 浏览器标签页
fmcw-gui --no-open --port 0   # 只起服务,打印地址;Ctrl+C 停
```

实时工作台:左边 88 个控件就是配置字段,改一个数 250 ms 后统计引擎重算(线性化 chirp 引擎 0.2 s;默认的逐周期引擎动环路参数 3.3 s、其余 0.9 s)。
每个外部数字旁边是出处标签,点开看来源表的条目;在页面上改过的数标 `assumed`。灰掉的控件写着在什么设置下才起作用;配置层不收的改动,它的原话显示在页顶,上一次合法结果留着。
距离-多普勒图来自时域引擎的一帧(约 6.5 s),是一个带进度、可取消的任务;统计引擎的结论不依赖它。可复现卡给 seed、配置哈希、vendored pin 与等价的 Python 调用。

**预览**:配置用逐周期 chirp 引擎(默认)时,改数后先显示同一组参数在线性化引擎上的结果,标着"预览"并写明哪三个数还不是最终值(鬼目标期望检出、相噪残余、chirp 误差 RMS),
逐周期结果算完自动换上。频段取舍页和扫描页同样分两遍(0.2.32):先出每一步在线性化引擎上的结果(默认配置约 2–3 s),逐周期那一遍(11–15 s)随后自动算完换上,
预览条写明屏幕上的数在不在"还不是最终值"的那三个里。
**多目标**(0.2.32):"更多目标"一组里"加一个目标",每行是一个点目标(类型、距离、速度、角度、RCS;RCS 留空按类型取来源表的数);配置层不收的行在行内显示它的原话。
**配置文件**:参数栏顶上"载入 YAML""导出 YAML";导出的文件 `load_config` 直接能读,`budget_report.py` 等命令行工具照用。

另外三页读同一份当前参数(参数只在工作台改):
- **系统框图**:整条链 25 个环节,每一级的数、出处标签和这一级之后的量;电平图;三个引擎各算哪一段。
- **频段取舍**:当前扫频和四个候选,每一行是一份真的配置(回退到刚好压在治理档上限),数是那份配置自己的报告;"用这一档"把表单改过去。
- **扫描**:一个数值控件从一头到另一头(2–41 点),看一个结论数;"用这个值"写回表单。逐周期引擎下 9 点要 9–35 s,是带进度、可取消的任务,先出预览。
- 工作台上的**测角卡**(MIMO 配置才有):阵列几何、主目标的角谱、读出角度与它的偏置和精度。
- 工作台上的**基线**:钉住当前一组参数,之后每次改动列出变了哪些控件、每个结论数朝哪边动。

分层(页面只画不算):
- `fmcw_radar.guispec` 描述:`controls()`(默认值读自 `RadarConfig()`)、`resolve(cfg, path)`(留空字段背后库实际取的数、出处标签、来源表的键)、`tags(values)`、
  `inert(values)`、`refused_choices(values)`、`values_to_config(values)`(经 `config_from_dict`,与读 YAML 同一条路)、`band_switch(values, kind)`、`spec()`。值一律用配置的 SI 单位。
- `fmcw_radar.guiutil` 计算:`run_report(values)`(其中 `report` 就是 `report.build(cfg)`)、`run_frame(values)`(时域引擎一帧 + 过门限格的分类)、`band_tradeoff(values)`、`run_sweep(values, path, lo, hi, points)`、`run_report(values, baseline, preview)`(带基线对比;`preview=True` 时逐周期配置先给线性化引擎的结果)、`export_yaml(values)` / `load_yaml(text)`、`validate(values)`、`config_hash(cfg)`。
- `fmcw_radar.webhost` 分发:`Api().call(route, req) -> (code, payload)`;路由 `version` / `spec` / `config` / `sources` / `run` / `validate` / `band` / `frame` / `sweep` / `bands` / `yaml/export` / `yaml/load` / `configs` / `jobs` / `jobs/<id>` / `jobs/<id>/cancel`,
  HTTP 下在 `/api/` 之后。不经浏览器也能用:`Api(backend="thread").call("run", {"values": {"target.range_m": 10.0}})`。

## 工具

| 命令 | 作用 |
|---|---|
| `python tools/budget_report.py cfg.yaml [-o out.md] [--json out.json] [--sources] [--targets scene.yaml]` | 预算一页;`--targets`(0.2.40)用场景文件里的目标整个替换 config 的 |
| `python tools/fingerprint.py record a.json` / `compare a.json b.json` | 数值指纹(铁律 7) |
| `python tools/vendor_check.py --strict [--siblings polar_tx=/path]` | vendor 漂移 |
| `python tools/run_examples.py --smoke` / `--save new/` | 示例冒烟 / 全量存输出 |
| `python tools/example_drift.py compare new/` / `accept new/` | 哪些文档数字过期 |
| `python tools/export_lo_profile.py cfg.yaml out.yaml` | 导出 LO 剖面文件 |

**场景文件**(0.2.40,`--targets`;库里是 `fmcw_radar.scene.load_scene` 与 `report.build(cfg, scene)`):一个 YAML 映射,只有 `target`(主目标)和可选的 `extra_targets`(列表)两个键,
每个目标的字段同 config(`kind`、`range_m`、`velocity_mps`、`angle_deg`、`rcs_dbsm`)。它整个替换 config 的目标,没写的字段取默认值;来源表里没有的类型写 `kind: custom` 加 `rcs_dbsm`。
报告的 `scene` 节点记 `{"source": "file", "file", "sha256", "n_targets"}`(不用时 `{"source": "config", "n_targets"}`)。

```yaml
target: {kind: human, range_m: 4.0, velocity_mps: 1.2}
extra_targets:
  - {kind: custom, range_m: 4.15, velocity_mps: 2.8, rcs_dbsm: -12.0}
  - {kind: custom, range_m: 2.5, velocity_mps: 30.0, rcs_dbsm: -25.0}   # 超出 ±v_max:报告标出图上的速度与折叠次数
```

## 示例

| 文件 | 内容 |
|---|---|
| `00_single_target_rd_map.py` | 单目标距离–多普勒图,SNR 对雷达方程;末尾在 `radar_60g_subarray_g36_x10lo` 上再印一行两引擎之差(0.2.39) |
| `01_phase_noise_vs_range.py` | 相噪旁瓣随 τ(0.1–100 m),闭式 vs 合成 |
| `02_chirp_nonlinearity.py` | ADPLL 曲线(event / response / 校准)对距离分辨率与旁瓣,解析二次项参照 |
| `03_bandwidth_window_resolution.py` | 扫频宽度 × 窗 → 分辨率表,时域实测对 c/2B 与 Harris 表 |
| `04_statistical_vs_time.py` | 统计 / 时域一致性:SNR 三距离、相噪旁瓣、非线性剖面 |
| `05_multi_target_masking.py` | 四目标的遮蔽表(窗裙 / 相噪)与时域 `found_targets` |
| `06_cfar_curves.py` | CA-CFAR 的 Pd / Pfa 蒙卡对闭式,CFAR 损失;图上的格相关:有效训练格数、guard 表、每格精确 Pfa 对噪声图与时域纯噪声帧 |
| `07_mimo_angle.py` | 2 × 4 TDM-MIMO:互耦三来源与校准、TDM 补偿、CRLB 与估计器的期望散布(四个因子)、斜视、双目标各自的角 |
| `08_tx_leakage.py` | 泄漏预算,高通前后的削波与目标 |
| `09_band_tradeoff.py` | 规管合规(47 CFR §15.255(c)(2)):各频段的 EIRP 上限、分辨率、上限下的 SNR、关断时间与最高帧率;发射天线增益在上限下不起作用(变的是回退量) |
