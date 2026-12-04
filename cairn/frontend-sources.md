---
type: project_topic
status: active
summary: "60 GHz 前端的数从哪来,以及接收机的两级压缩(0.2.9:两个引擎里的 Rapp 限幅,满功率时泄漏让回波掉 10.7 dB、SNR 掉 2.3 dB;推翻了 0.2.8 的'1 阶高通不够';0.2.20 默认回退 8 dB 后泄漏在带外压缩点之下 4 dB,回波只掉 1.5 dB):发射功率 / NF / 两个接收压缩点 / 收发隔离读 mmw60_trx 来源表里读过原文的条目(一颗雷达芯片的手册、一篇板上阵的文章),天线增益与增益档仍是占位;为什么只 vendor 来源表不 vendor Frontend60;压缩点为什么是两个量;换数之后哪些结论变了(泄漏强 7 dB,1 阶高通不够,带外裕量 −4 dB)。"
tags: [frontend, sources, mmw60_trx, compression, leakage, vendor]
contains: [decision, lesson, experience]
created: "2026-11-12"
updated: "2026-11-18"
related: [architecture-invariants, mimo-angle]
authoring_mode: ai_generated
---
# 前端数字的出处(0.2.8)

## 背景

0.2.7 及以前前端是 13 项 × 两个频段的占位(`source: assumed`),等 mmw60_trx 的前端。消费清单提在 mmw60_trx#14;它在 main@`ef0f00c` 落地了三个面
(接收前端、收发隔离、发 / 收天线增益)和两个压缩点字段。过程中两边各查了一轮公开数字,三份原文由用户上传后对照过(`cairn/Reference/2026-11-12-frontend-survey.md`)。

## 当前结论

- **读什么**(60 GHz 档;`data/sources.yaml` 里带 `upstream:` 的五条,`source: spec`,各带引文与章节):

  | 量 | 值 | spec_sources 的引用(0.2.10 起;0.2.8–0.2.9 是 mmw60_trx 表里同名的条目) | 原文 |
  |---|---|---|---|
  | `tx_power_dbm` | 12 dBm | `rx60.radar_iwr6843#tx_power_dbm` | TI IWR6843 手册 SWRS219F 7.9 节 |
  | `nf_db` | 12 dB | `rx60.radar_iwr6843#nf_db` | 同上(表里的典型值) |
  | `p1db_oob_dbm` | −12 dBm | `rx60.radar_iwr6843#p1db_in_oob_dbm` | 同上,脚注 (1) |
  | `p1db_inband_dbm` | −34 dBm(40 dB 增益) | `rx60.radar_iwr6843_fig7_2#p1db_inband_dbm@gain_db=40` | 同上,图 7-2(目读 ±1 dB) |
  | `tx_rx_isolation_db` | 20 dB | `isolation.tx_rx_tue2018_no_ebg_min_db`(derived:40 − 20;0.2.9 及以前本库自己解析 `#with_ebg_db-improvement_max_db`) | Adela 等,IEEE TAP 66(10) 2018 |

- **不读什么**:天线增益(各 10 dBi)与 RX 增益档(40 dB)仍是 `assumed`。天线增益是设计选择:读到的是封装内 2 dBi(mmw60_trx 的通信收发机条目)与板上 8 元阵实测约 12 dBi(Adela 2018),
  差 10 dB,而 MIMO 阵元两者都不是;对 SNR 是 1 dB 对 1 dB,所以不拿一个不对口的数冒充出处。LO、TDC 抖动、互耦、77 GHz 一档的全部也仍是占位(0.2.8 时 23 条 `assumed`、5 条 `spec`、9 条 `survey`;0.2.11 起 25 / 6 / 6,另 2 条 `derived`:`rx_rapp_p` 两条占位,氧气与人体 RCS 改读 spec_sources;
  0.2.12 起 24 / 7 / 6 / 2:60 GHz 的 TDC 分辨率读 Wu、Staszewski、Long(JSSC 2014)的 12.2 ps,`spec_sources:adpll60.wu_jssc2014_tdc#tdc_res_s`,fmcw_radar#17,机理与后果见 `cairn/chirp-engine.md`;
  0.2.13 起 25 / 11 / 0 / 3:最后 6 条 survey 读了原文(fmcw_radar#19)——4 条窗宽是 Harris 1978 表 I(spec),乘用车 10 dBsm 是 ISO 19206-3 车尾远处带子的下界(derived),
  角反射器改成本库自选的测试目标(assumed:15.6 cm 三角形三面角在 60 GHz 是 20 dBsm;原 cite 的"10 cm、~10² m²"按同一公式只有 12.2 dBsm))。
- **决定(contains:decision):只 vendor 来源表,不 vendor `Frontend60`。** 0.2.8–0.2.9 是 mmw60_trx 的 `spec.py` 与 `data/spec/survey.yaml`;**0.2.10 起这些条目迁进了共享库 spec_sources**(fmcw_radar#13),vendor 的是它的 `reader.py` 与 `data/frontend60.yaml`,`vendor/mmw60/` 只剩 ×10 LO 剖面。理由:(1) `Frontend60` 站在 wifitrx 整条收发链上;
  (2) 它的基准前端 `surveyed_frontend` 取的是通信收发机(Asada 2011:增益 27 dB、NF 6.1 dB、天线 2 dBi、带外压缩点 None),雷达最要紧的带外压缩点在那一档是空的,只有它表里的雷达芯片条目有。
  代价是没有"同一个 `Frontend60` 实例",只有同一份数和出处;已在 #14 说明。
- **决定:数写两遍、加载时核对。** `sources.yaml` 的条目自己带 `value`(这张表要能单独读、`grep source:` 要数得对),`upstream:` 指向 vendored 表的条目与字段
  (`#字段`、`#字段@轴=值` 曲线上的一点,用 spec_sources 读取器的 `ref()`,**只查找**);`load_sources` 发现两边不等就拒绝加载。重新 pin 之后上游的数动了,测试之前加载就先失败。
  更正(0.2.10):0.2.8 时本库的解析器还认 `#a-b` 两字段之差,隔离度就是这么取的;共享库把式子挪成一条 derived 条目(note 里写公式),引用里出现减法现在被拒。
- **压缩点是两个量(contains:lesson)。** 雷达芯片的手册把接收压缩点分成带外(用远低于最低高通截止的 10 kHz 连续波测:高通之前的那几级)和带内(随增益每 dB 降 1 dB:输出端的固定电平)。
  0.2.7 及以前只有一个 `p1db_dbm`(−20 dBm),泄漏预算和回波裕量共用。现在:回波对带内点(`cfg.p1db_inband()`,config 改增益时沿图 7-2 的直线折算);
  泄漏的每一项按拍频在高通截止的哪一侧选点(`link/leakage.py`,`p1db_kind`)。77 GHz 一档两个点都沿用原来的 −20 dBm(没有出处)。

> **0.2.20:默认发射机回退 8 dB**(`frontend.tx_backoff_db`,60 GHz 档的占位 8 dB = 12 + 10 − 14,`assumed`;EIRP 到 §15.255(c)(2) 的 14 dBm,`cairn/regulatory-compliance.md`)。
> 12 dBm(spec)没有动:它是器件能发多少;实际按 `tx_power_dbm − tx_backoff_db` = 4 dBm 算。**本文下面两节的数都是满功率(回退 0 dB)的**,机制测试也固定在满功率上;
> 默认配置上对应的数:5 m 人体格点 SNR 43.34 dB(P_r −93.11 dBm,C/N0 68.80 dBHz);泄漏在接收端 −16 dBm,对带外压缩点 **+4 dB**(满功率 −4 dB);
> 泄漏自己 −0.56 dB、回波 −1.47 dB、热噪声 −1.43 dB、SNR −0.04 dB(`radar_60g_mimo` 43.34 → 43.28 dB);回波的镜像 −19.4 dBc;2 阶 200 kHz 后 ADC 裕量 +36.5 dB、阶跃 6.00 V、推荐 blanking 4.33 µs
> (0.2.36 膝部 1.618 起;占位 p = 2 时 −0.50 / −1.49 / −1.44 / −0.05、43.27、−18.5 dBc、+36.4 dB、6.04 V、4.34 µs)。
> "隔离不够的代价是灵敏度"这条结论在满功率上成立;合规的功率恰好把泄漏带到压缩点以下,代价基本消失——换成 20 dBm 的档(回退 2 dB,泄漏 −10 dBm)又回到压缩点以上 2 dB(没有量)。

## 换数之后变了什么(numbers-move)

- **SNR 几乎不动**:发射 +2 dB、NF +2 dB 抵消,只剩量化份额变小的 +0.04 dB(5 m 人体 51.30 → 51.34 dB;C/N0 76.76 → 76.80 dBHz)。P_r −87.1 → −85.1 dBm。
- **泄漏强了 7 dB**(发射 +2、隔离 −5):接收端 −15 → −8 dBm,阶跃 7.2 → 16.1 V,推荐 blanking 4.5 → 5.4 µs(2 阶 200 kHz;0.2.9 的式子下 5.5)。结论层面的变化:
  - 1 阶 200 kHz 高通不再够:高通后泄漏正好在 ADC 满幅,稳态削波 78 %(占位时 2.7 %)。
    **更正(2026-11-12,0.2.9)**:这是线性接收机的结论。前级本身会压缩泄漏(−5.24 dB),ADC 看到的泄漏低 5 dB,1 阶 200 kHz 后还有 5.3 dB 裕量、只削飞回瞬态(3.1 %);
    代价换到了回波上(见下一节)。`frontend.compression: false` 时仍是 78 %。
  - 2 阶 200 kHz:ADC 裕量 +35 → +28 dB,削波 3.5 → 4.1 %,blanking 后每 chirp 末尾剩 3 个削波样本(原 1 个;引擎循环砖墙的环回)。
  - 对压缩点:无高通 −26 dB(带内),有高通 **−4 dB**(带外)。占位时报的是单一的 −5 dB。按这组有出处的数,不加隔离结构的板上阵 + 这颗芯片的前级吃不下自己的泄漏;加文章里的 EBG(40 dB)是 +16 dB。
- 机制类测试(高通、blanking、窗重配)固定在原来的一对数上(10 dBm、25 dB,`tests/test_leakage.py::_hpf`),阈值保持原义;默认档的新结论由 `test_sourced_leakage_level_and_what_the_high_pass_must_do` 守着。

## 接收机的压缩(0.2.9,`link/compression.py`)

- **模型(contains:decision)**:每个压缩点一级 Rapp 限幅(AM/AM,保相位),膝部 `rx_rapp_p`(0.2.36 起 60 GHz 档 1.618,有出处,见下一节;之前是占位 2)。第一级在高通之前,1 dB 点 = 带外 P1dB,作用在复拍频包络上——
  对 LNA / 混频器而言那就是 RF 包络;第二级在高通之后、ADC 之前,1 dB 点 = 带内 P1dB(随增益)。两个点都按接收增益折到 ADC 的标度。时域引擎(`beat_frame(compress=...)`)
  逐样本过这两级;统计引擎用闭式:弱信号跟着强信号(回波跟着泄漏),在自己的频率上保留 (F′ + F/B)/2 的幅度、关于强信号频率的镜像得到 (F′ − F/B)/2、
  白噪声保留 (F′² + (F/B)²)/2 的功率(同相分量看斜率、正交分量看弦),对一个 chirp 上泄漏合成包络的时间(按距离窗加权)取平均;强信号自己保留 mean(F²)/mean(B²)。
  闭式对合成样本:信号 / 镜像 / 强信号 0.001 dB 内,噪声 0.1 dB 内(`tests/test_compression.py`)。`frontend.compression: false` 是线性接收机(0.2.8 及以前)。
- **数(默认档,泄漏 −8 dBm 比带外点高 4 dB,2 阶 200 kHz)**:泄漏自己 −5.24 dB;回波 −10.65 dB;热噪声 −8.35 dB;SNR −2.30 dB(加上不受压缩的 ADC 量化噪声 −2.68:
  `radar_60g_mimo` 的格点 SNR 51.34 → 48.66 dB);回波关于泄漏拍频的镜像 −1.5 dBc(落在负拍频,正距离半边看不到)。时域引擎同一帧开关压缩:回波 −10.71、底 −8.11,
  SNR 差与统计引擎 0.35 dB 内;p = 1 / 占位那一对数(−15 dBm)时回波 −5.91 / −2.18 对 −5.89 / −2.18。加文章里的 EBG(40 dB)一切 < 0.01 dB。没有泄漏的帧逐位不变(增益偏离 1 的部分小于 ADC 的一个台阶)。
- **结论变了(contains:lesson)**:压缩把问题从 ADC 搬到了回波上。线性接收机说"1 阶高通不够,ADC 满幅";有压缩时 ADC 有 5.3 dB 余量,但回波掉 10.9 dB、SNR 掉 2.3 dB——
  隔离不够的代价是灵敏度,不是削波。预算的"还需要的高通衰减"按滤波器输出读(第二级饱和后的电平会骗人:无高通时饱和在 ADC 满幅之上 1 dB,读出来只"缺 7 dB",实际缺 29 dB)。
- **读法(没核实)**:手册的带外 P1dB 只说了测试信号(低于高通截止的 10 kHz 连续波),没说量的是那个音自己的 1 dB 压缩还是带内增益降 1 dB。本库取前者;若是后者,
  那一级自己的点高 2.7 dB(p = 2),所有效应变弱。p 的灵敏度:1 / 2 / 3 → 回波 −5.9 / −10.65 / −12.2 dB,SNR −0.5 / −2.3 / −2.9 dB。

## 膝部有了出处(0.2.36,spec_sources#65,contains:decision + lesson)

- **原来**:两级的膝部 `rx_rapp_p` 是占位 2,"没有读到过接收机的 AM/AM 形状"。本节上面"数"那几条都是 p = 2 时量的,保留作对照。
- **出处**:spec_sources#59(jcas60 要的)建了两条实测的 60 GHz CMOS 压缩曲线;本库在 spec_sources#65 请它按本库的 Rapp 形式把膝部拟成 derived 条目。

  | 曲线 | 是什么 | p(小信号增益一起拟合) | 残差 rms / 最大 | p(把最小输入那点当成没压缩) |
  |---|---|---:|---:|---:|
  | Moody 2023(OSTI 3022982,Fig. 7(b),11 点) | 45 nm RF SOI 的 60–75 GHz 整条接收机,SSB 变频增益 | **1.618** | 0.085 / 0.199 dB | 1.544 |
  | Spasaro 2024(arXiv:2406.12115,Fig. 5(b),16 点) | 22 nm FDSOI 的 57 GHz 放大器 | 0.898 | 0.005 / 0.011 dB | 0.904 |

  两条都是读图值(±0.1 dB 量级),1 dB 点都钉在原文的数。两条都比占位 2 软。
- **取哪一个(decision,用户同意)**:60 GHz 档读 Moody 的 `p_free_gain` = 1.618(`60g_sensing.rx_rapp_p`,`derived`)。
  (1) 它是整条接收机;作者的报告写先压缩的是混频器的跨导级,在 IF 高通之前——正是本库被泄漏压缩的前级。
  (2) 两组拟合里取"小信号增益一起拟合"的:本库先提的是另一组(1.544),spec_sources 指出按那个 p 模型在最小输入那一点已经压缩了 0.139 dB,却被当成零下降的基准;
      放开小信号增益残差也更小(0.085 对 0.143 dB),而且和 jcas60 用的是同一个数。
  Spasaro 的 0.898 记作范围的下端。**它不是本库那颗雷达芯片(IWR6843)的曲线**,是同类工艺的参照;标签是 `derived` 不是 `spec`。
- **换数之后(numbers-move)**:只动开着泄漏的配置。

  | 泄漏 + 2 阶 200 kHz 高通 | p = 2(占位) | p = 1.618 |
  |---|---:|---:|
  | 默认(回退 8 dB):回波 / 热噪声 / SNR 损失 | −0.57 / −0.56 / 0.018 dB | −0.67 / −0.66 / 0.021 dB |
  | 20 dBm 档(回退 2 dB):SNR 损失 | 0.83 dB | 0.52 dB |
  | 满功率:泄漏自己 / 回波 / 热噪声 / SNR 损失 | −3.36 / −7.70 / −6.17 / 1.73 dB | −2.95 / −6.48 / −5.51 / 1.14 dB |
  | 默认:掉 1 dB 所需的隔离(开 / 不开高通) | 13.58 / 35.58 dB | 12.39 / 34.39 dB |
  | `radar_60g_mimo`(有 2 cm 反射体)满功率:回波 / SNR | −10.65 / −2.30 dB | −9.32 / −1.72 dB |

  **lesson**:软的膝部不是处处更宽容。泄漏在压缩点以下 4 dB(默认)时它压得**略多**(开始得早:0.018 → 0.021 dB),在压缩点以上才压得少(满功率 1.73 → 1.14 dB)。
  "高通值 22 dB 的隔离"不随膝部变(两个所需隔离一起动 1.2 dB)。
- 两引擎的一致性不受影响:`radar_60g_mimo` 时域的目标本地 SNR 对统计的每 look SNR,默认 38.92 对 39.10、满功率 44.88 对 45.14 dB(p = 2 时 38.95 / 39.09、44.08 / 44.49)。
- 留下的(ROADMAP P1 #4(b)):第二级(IF)的膝部用同一个数、没有自己的出处;77 GHz 档仍是占位 2;AM/PM 原文没有;满功率下时域的削波比例与目标对图峰的电平没有在新膝部上重跑。
  BGT60TR13C 手册的 RX P1dB(min −10 / typ −5 dBm)测试条件一栏是空的,当不了 P1 #4(a)"带外 P1dB 是哪种读法"的旁证。

## 经验

- **坑(contains:搜索摘要里的出处归属不可信)**:第一轮只读搜索摘要时,"AN600 给了天线增益 2.0 / 3.5 / 5.0 dBi"是摘要把别处的数安到了那份文档头上;"带内 P1dB:8 dB 增益 −48 dBm"是坐标轴刻度。
  两条都是对着 PDF 才发现的,第一条还被 mmw60_trx 转引进了它的表(后来删了)。数和"哪份文档说的"都要对原文;没对之前不要拿它下结论(当时已经写了"占位偏高")。
- **坑(contains:"不加 EBG 的隔离度"没有整机实测)**:摘要说"40 dB,比不加好 15–20 dB",读起来像两个实测相减。正文:没有不加 EBG 的整机样机,那条曲线是仿真(21–27 dB);
  不加 EBG 的实测只有天线级(21–28 dB)。取 20 dB 与 mmw60_trx 一致,比读到的范围低 1 dB。
- 没做的在 ROADMAP:NF 不随增益变(图 7-2 上 40 dB 增益是 11.0 dB,用的是表值 12);天线增益等一个对口的出处;77 GHz 一档全是占位。
  (0.2.8 时这里还写着"时域引擎不建模压缩",0.2.9 做了,见上一节。)
