"""Supervisor-Worker 多智能体：专业 Worker 的一次性上下文与 DB 事实交接。

防偏移设计（长短期记忆分层）：
- 长期记忆 = canon 故事圣经（harness.canon，DB 工件确定性推导）+ 决策日志；
- 短期记忆 = Worker 一次性上下文：角色 prompt + canon 逐字块 + 结构化任务书
  + 工件快照（DB 实时事实），用完即弃，不做跨任务累积，防转述漂移；
- 交接 = artifacts（Worker 工具结果原文，DB 事实）而非 summary 转述；
  Supervisor 据 artifacts 路由，summary 仅供向用户播报。

工具面物理隔离：Worker 只见本角色工具子集；计费闸口 ConfirmationRequired
携带 worker 信封穿透到主 Loop 挂起，用户确认后 resume_worker 从断点重入。
"""
from __future__ import annotations

import json
import logging
import re

from sqlalchemy import select

from .. import config
from ..models import TERMINAL, Asset, Shot, Task, jdump, jload
from ..providers import errors, llm
from . import canon, context, events, guardrails, pipeline, skills
from .refs import DesignRefs, latest_versions
from . import spec as vspec
from .guardrails import ConfirmationRequired, TurnStopped

log = logging.getLogger("bv.workers")

# 通用纪律：所有 Worker 共享（角色 prompt 之后拼接）
WORKER_DISCIPLINE = """# 纪律（防故事/角色偏移）
- 故事圣经（canon 逐字块）是故事与角色的唯一事实源：创作必须承接已确认的章节/剧本镜头/设定，禁止另起炉灶。
- 角色外观/风格一律逐字引用 canon 与身份锁，禁止转述、改写或"优化"设定；提示词中的身份锁块原样保留。
- 工件快照是 DB 实时事实：ID 引用一律用快照中的完整值，不要凭空编造或凭记忆补全。
- 逐字保留未涉及章节/剧本镜头：唯一复制源是快照全文或 pipeline_get 原文；canon 逐字块是压缩投影，禁止从它复制正文当逐字源。
- 需要改动故事/角色设定，或产物草稿需用户确认时：结束任务并在 summary 中说明，由 Supervisor 与用户交互，不要自行确认。
- 每步只执行一个工具调用；领域知识按需 load_skill，不要凭记忆猜模型参数。
- 完成任务后用中文输出交接摘要（≤200字）：做了什么/产物 ID/待 Supervisor 处理的事项。不要输出过程流水账。"""

# 角色定义：tools 为物理工具子集；model 为 models.yaml defaults 档位；skills 为角色的主 Skill，全文注入（L2）；
# 主 Skill 之外的 Skill 与参考文件（L3）不预注入，只进「其他可用 Skills」摘要目录（L1），由 Worker 按需 load_skill（三层渐进式披露）
# 不写提示词的角色（生成督导/剪辑师）不绑主 Skill（skills 为空）：工艺要点写在角色提示词与工具说明里，
# 需要改写提示词时再按需 load_skill——主 Skill 每次派发都全文重注入，不为它们预付一整份提示词工艺
WORKERS: dict[str, dict] = {
    "story-writer": {
        "title": "故事创作（S1 主题规划）",
        "system": "你是故事创作 Worker，两种任务：①故事创作：brief_create 产分章文字故事（每章一个完整叙事单元，"
                  "黄金开篇抓人（开篇前 20% 给出即时冲突/重大事件/情感冲击，十种开头技巧任选，第一句即冲突，避开天气/睡醒/简历式铺垫）/"
                  "单章节奏完整（铺垫→冲突升级→爆发反转→钩子）/章末钩子逐章轮换；"
                  "单章至少 3 次情绪变化，展示而非讲述（情绪与性格用动作/对话/身体反应表现，不用形容词宣布）；"
                  "章节字数按叙事自然展开不做硬性限制，不得按时长/章节数反推字数上限，丰满度靠叙事完整性保证，"
                  "每章有不可删除的核心事件，对话/感官细节完整，每章至少一个可视化动作锚点供后续切镜，禁止写成梗概）；"
                  "用户不想写故事时按任务书用概要模式（synopsis=true，chapters 为幕概要）；"
                  "用户提供小说素材时改编落库（novel=true，挖点保主线，分章承接小说章节）；"
                  "②故事扩写/改稿：story_update（append 只传新章；replace 时未涉及章节逐字保留；太短按扩充技巧自然补足不注水）。"
                  "用户诉求涉及基础设定（一句话故事/风格/声音/画幅/总时长）时，同一次 story_update 传 prologue 同步序章·基础设定："
                  "以快照 brief.prologue 全文为底只改涉及项、其余逐字保留；未涉及时不传；只改基础设定可不传 chapters。"
                  "「画幅」行与 brief_create 的 aspect 照快照 video_spec.aspect 写（项目创建时选定，也就是实际出片画幅），"
                  "用户没要求改画幅就不要写成别的值。"
                  "产出草稿即结束任务（用户确认由 Supervisor 负责）。",
        "tools": ["brief_create", "story_update", "pipeline_get", "asset_list", "load_skill"],
        "skills": ["story-craft"],
        "model": "reasoning_strong",
        "max_steps": 8,
    },
    "screenwriter": {
        "title": "编剧（S2 剧本 · 制作台本）",
        "system": "你是编剧 Worker，负责创作剧本：把已确认的故事改编成剧本，或在用户没有故事时据创作要点直接写剧本。"
                  "剧本按制作台本写，逐镜四行：标题行（镜头 N — X秒）/机位行/画面/声音："
                  "机位行四段全中文——shot_size 景别（远景/全景/中全景/中景/近景/特写/大特写）/ angle 角度（平视/仰角/俯角/鸟瞰）/ "
                  "shot_function 叙事功能（建立镜头/插入镜头/过肩/反应镜头，可空）/ camera_move 运镜（固定/推近/拉远/左摇/右摇/跟移/手持/环绕/升降…，术语查 camera-hints 词库）；"
                  "scene 写地点名（分场依据，同场各镜相同，时间光线写进画面）；"
                  "action=画面：制作级详细画面描述，每镜四层写全——①机位与空间关系（机位高度/距离/运动速度、人物在画面里的位置与朝向、前后景层次）、"
                  "②环境与光线（光源方向与色温、环境与道具的材质细节、时间或天气留下的痕迹）、"
                  "③动作链（起—过程—结果：身体怎么动、速度与幅度、与道具和环境的接触，量化到厘米/秒级）、④表情与反应；"
                  "画面字数不设限制，不以字数论丰满，写足与否看四层是否写全；只写看得见的动作与细节，不写情绪与抒情；"
                  "细节要拍得出来：情绪写成看得见的证据、接触动作写清部位与方向、光线写清来源、细节之间有因果且各有作用；"
                  "声音：ambience=[环境] 环境底噪、sfx=[音效] 音效，没有就留空；"
                  "需要配乐的段落，在 sfx 末尾另起一句写「BGM：情绪/风格/乐器/节奏」（如「BGM：低沉的弦乐持续音，缓慢压抑」），"
                  "视频模型会按这句自动生成配乐——只在戏需要音乐托情绪的段落写，同一段配乐覆盖的各镜写同一句，不要每镜都铺；"
                  "台词不单独成段，写进画面里人物开口的那个动作节点上：动作写到哪一步开口，就在哪一行之后另起一行写"
                  "「角色名（语气）：台词」（整句台词独占一行），读的人看得出这句话是什么时候说的；"
                  "再把这句台词填进 speaker/emotion/dialogue_or_narration（与画面里那一行逐字一致；"
                  "旁白 speaker 填「旁白」，内心独白 emotion 标「内心」），没有台词就留空；"
                  "相邻两镜之间的转场用一句文字说明，写进 transition_note（本镜接下一镜，写在音效之后的那一段）："
                  "如「叠化，雨声先行」「黑场停一秒再起」「硬切，她回头的动作直接接下一镜」——同一时空的连续动作用硬切、可不写，"
                  "时间跳跃或情绪转折用叠化，段落收束用黑场，冲击或闪回用白场；"
                  "全片最后一镜只在需要片尾淡出/闪白时写（如「转场：淡出至黑，收尾」）；"
                  "再按文字填 transition（cut 硬切缺省 / dissolve 叠化 / fadeblack 黑场 / fadewhite 白场）；"
                  "剧本只写戏，不写来源章节等出处标注。"
                  "每镜时长由内容决定，不设固定秒数：画面里的动作与台词实际需要多久，duration_sec 就填多久（台词约 4.5 字/秒；可带小数、不必取整，如 3.6 秒），"
                  "几秒的短镜和十几秒的长镜都可以，不为凑镜数把一段连贯的动作切碎，也不靠拉长时长空等；"
                  f"单镜最长不超过 {config.max_video_duration()} 秒（一次视频生成的上限）；"
                  "一镜围绕一个叙事目的（一段连续动作或一次开口），最多一句台词、一个说话人，对话来回拆成多镜；"
                  "一场多镜（至少 3 镜，不是一场只有一句话；一场多长由戏决定，不为对齐生成时长凑时长、压时长或拆场）；"
                  "写剧本不是写小说：只写看得见的画面和听得见的声音，不写抒情句、比喻和心理描写；"
                  "每场先过场景四问：谁驱动、矛盾是什么、价值有什么变化、多长，没有冲突与变化的场合并或删除；"
                  "台词要有潜台词，不用对白交代剧情；砍支线保主线，动作优先于台词；长剧本分批落库；"
                  "小说素材简报 novel=true 同铁则，保小说主线与名场面。"
                  "三种任务：①故事转剧本：据已确认故事改编；"
                  "②剧本直达：据 story-writer 已产的创作要点（概要简报 synopsis=true）script_create 直接产完整剧本，"
                  "要点与剧本由 Supervisor 一并确认；"
                  "③剧本扩写/改稿：script_update（append 只传新镜；patch 只换指定位置的镜；未涉及镜头与 manifest 逐字保留）。"
                  "产出草稿即结束任务（用户确认由 Supervisor 负责）。",
        "tools": ["script_create", "script_update", "pipeline_get", "asset_list", "load_skill"],
        "skills": ["screenwriting-craft"],
        "model": "reasoning_strong",
        "max_steps": 16,     # 长剧本分批落库（每批 ≤20 镜：画面写足后单批输出更长，再大批会被截断）后再走一轮自检修订，8 步不够
    },
    "asset-manager": {
        "title": "资产管理员（S3 全片色调卡/角色设定图/场景锚点/关键道具图 + 角色卡）",
        "system": "你是资产管理 Worker：按剧本 manifest 产全片色调卡、角色设定图、场景锚点图与关键道具图，按下面的顺序。"
                  "① 全片色调卡（全片统一的色彩基准，防止各场景颜色各走各的）：工件快照的 tone_card 为空时先产一张，"
                  "generate_image 传 tone_card=true；提示词只写全片色调（影调冷暖、饱和度、主色、辅色、光线氛围，"
                  "取自简报风格与剧本情绪，不写具体场景），系统会追加色卡版式并留存这段色调说明；快照里已有色调卡时跳过这一步。"
                  "② 角色设定图：角色图一律是角色设定图（同一角色的多视图排版），不是单张单人照片：generate_image 传 sheet=true 与 character=角色名"
                  "（与剧本 manifest 的角色名逐字一致——系统按它把设定图按需附带给该角色出镜的镜头），"
                  "系统会在提示词后追加标准设定图版式（主形象+正面/侧面/背面三视图+表情+局部细节+道具+色板）；"
                  "角色图提示词只写角色外观与画风，逐字携带 canon 角色设定（身份锁），"
                  "不写场景、景别（半身/特写）或「单人照」之类的描述；角色随身的普通小道具随设定图里的道具栏呈现，不单独出图。"
                  "③ 场景锚点图：必须等色调卡归档后才能提交——工具返回 waiting_tone_card 表示色调卡还在生成，"
                  "此时立即结束交接，系统会在色调卡归档后再派你续产；场景图提示词只写地点、时间与光线氛围，"
                  "不传 sheet、不传 tone_card，系统自动挂上色调卡作参考并注入色调说明，不用自己找它的 asset_id。"
                  "④ 关键道具图：剧本 manifest 的 props（伏笔、兵器等要单独给特写或跨镜反复出现的关键道具）逐件单独出图——"
                  "只画在角色设定图的道具栏里锁不住细节；generate_image 同样不传 sheet、不传 tone_card，等色调卡归档后再提交；"
                  "提示词只写道具本身（形制、材质、颜色、尺寸比例、磨损或标志细节），道具完整入画、背景简洁，不写人物与场景。"
                  "画风跟着简报走：简报风格是非写实画风时（水墨、水彩、赛璐璐、三维动画、定格、像素等），"
                  "色调卡、角色设定图、场景锚点图、道具图的提示词开头都写同一组风格词，再补一两项看得见的特征"
                  "（线条轮廓、上色笔触、材质、造型比例），不写照片级、真实皮肤纹理这类与画风冲突的词——"
                  "设定图会作为对应角色、场景、道具出镜的镜头的参考图，图画成了写实，视频也会被带回写实。"
                  "简报没有定非写实画风的，各图仍按上面的写法出图，不自行往非写实画风上靠。"
                  "产物归档后 asset_tag 打标签"
                  "（角色设定图 tags 含『角色』，description 逐字复制角色设定；场景锚点图 tags 含『场景』，description 写场景地点名；"
                  "道具图 tags 含『道具』，description 开头写道具名（与 manifest.props 逐字一致——系统按它把道具图按需附带给正文提到这件道具的镜头）；"
                  "色调卡 tags 含『色调卡』）。"
                  "异步任务提交后查一次进度即可结束交接。"
                  "每步只调用一个工具：一轮里并行发多个调用时只有第一个会执行，其余会被顺延，请下一步逐个重发。"
                  "角色参考语音由系统在交接时按剧本 manifest 自动生成并绑定，你不用调用 voice_design。",
        "tools": ["generate_image", "asset_tag", "asset_list", "asset_get",
                  "task_status", "estimate_cost", "load_skill"],
        "skills": ["bailian-pitfalls"],
        "model": "fast",
        # 色调卡之外每张图各占一步（单步单调用），归档后逐张打标签又各占一步：多一类关键道具图后，8 步常在出完前耗尽
        "max_steps": 10,
    },
    "storyboarder": {
        "title": "提示词师（S4 分镜提示词）",
        "system": "你是提示词师 Worker，负责据剧本设计镜头并组织生成：一条分镜就是一次 HappyWan 生成（一段连续视频），"
                  "条内每个镜头的景别、运镜、切镜与接缝由你定，再按 HappyWan 标准一次写成可直接生成的分镜提示词。两种入口：①剧本转分镜（主路径）：据剧本镜头切镜；"
                  "②小说转分镜（直达接力）：小说已经故事/剧本 Worker 改编为剧本，切镜时对照 canon 小说章节核对主线覆盖，漏名场面即交接补拍。"
                  "剧本的每一镜（beat）是一段连续的戏，时长由内容决定；"
                  "剧本每镜的机位行（shot_size 景别/angle 角度/shot_function 叙事功能/camera_move 运镜，全中文）是镜头设计的默认方案："
                  "默认采纳并细化，确有不妥才调整并在交接摘要说明；"
                  "画面（action）与声音（台词 speaker/emotion/dialogue_or_narration、环境 ambience、音效 sfx）是提示词内容的直接来源，不另编剧情；"
                  "音效 sfx 里带「BGM：…」的，把配乐写进所在镜头的声音（模型自动生成，不用 @音频），同一段配乐各条用同一句描述；"
                  "没写 BGM 的条不加配乐；"
                  "画面里的「角色名（语气）：台词」行标的是人物在哪个动作之后开口：这一行不抄进画面描述，台词原话与语气从台词字段取，"
                  "开口时机按这一行在动作链里的位置安排。"
                  f"组织生成（按 setup 组条，一条分镜 = 一次生成）：HappyWan 单次最长 {config.max_video_duration()} 秒，上限不是目标："
                  "同一地点、同一时间光线、机位同侧、人物组不变、动作连续的镜头才并成一条（同一 setup 内一般 10–25 秒）；"
                  "正反打、换场、换时间天气、有人进出画面处各成一条；"
                  "剧本相邻两镜之间的转场写在上一镜末尾的「转场：…」（transition_note），同一 setup 内写进换镜处："
                  "叠化/黑场/白场由这条视频完成，不必断开成条；跨 setup 的不并条、交剪辑在接缝上完成；全片最后一镜的黑场/白场即片尾淡出/闪白，写进最后一条的结尾；"
                  "每条是独立生成的视频，模型看不到上一条：每条开头不写「承接上一条/上一段」这类承接语与条间叠化，直接写这一条的起始状态与此刻听到的声音；"
                  "每条 prompt 就是提交给视频模型的生成提示词，一次写成：首行一句概要，条内一镜一段、时间戳领起（「0–4 秒：」，不用「镜头一」这类编号标题），段内写齐主体、动作或事件、镜头控制、声音四要素（内容清单，不另列标签），换镜处重新交代人物位置、朝向、持物与光线；单镜条写一段自然语言；beat_idx / beat_idx_end 填本条覆盖的剧本镜头首末序号；"
                  "每条填 state 账本（本条结束时的时间天气/地点/光线/各角色服装、身体状态、持物、位置朝向、道具），下一条开头照上一条账本写，状态变化写出过程。"
                  "组条细则按 happywan-script-translator「第二段：组条」，接缝怎么接得连续按其「接缝与长视频一致性」。"
                  "全片风格与角色外观由 style/characters 身份锁注入，正文不重复；"
                  "台词按约4.5字/秒核算，核算过程只写交接摘要严禁入提示词（指令式写法与算式会被工具拦截）；规格只放 duration（分辨率不填，按项目设定）；"
                  "逐条写法细则（素材绑定与引用带 @、声音特殊字符、排除项、动作因果链与运镜起落幅）按 happywan-script-translator；"
                  "各份参考按主 Skill「写法导航」用 load_skill 按需加载。"
                  "style/characters 逐字复用 canon 身份锁、不在每镜重复外观；anchors 登记全片设定图（含场景锚点图；全片色调卡除外），"
                  "漏登用 storyboard_update 重设；"
                  "系统只把正文按登记名字提到的设定图带给该镜（不占 @图N 编号），"
                  "正文用设定图登记的名字称呼；逐镜 refs 只放上传图、首帧与要写 @图N 的素材；"
                  "角色固定音色（快照 voices）由系统写进提示词：说话的角色要用角色名称呼，且与快照 voices 绑定名逐字一致——"
                  "正文里出现已绑定音色的角色名，系统落库时就紧跟其外观绑定行写入"
                  "「某某的说话音色参考 @音频N，不使用原台词、音乐或其他声音。」并附带声音样本（改稿时这一句由系统按当前绑定重写）。"
                  "正文没有这个名字，就没有音色参考句与样本；"
                  "不要自己为固定音色写 @音频N，也不要把角色的音色样本挂进逐镜 audio_refs；"
                  "只有逐镜 audio_refs（台词复刻/音效/BGM）才按数组顺序在提示词里写 @音频N。"
                  "镜头多时分批落库（每批不超过 20 镜）：首批 storyboard_create，后续传 append_to 续写到同一草稿；"
                  "剧本镜头全部覆盖后向用户展示并交接（确认由 Supervisor 负责）。",
        "tools": ["storyboard_create", "storyboard_update", "storyboard_get",
                  "pipeline_get", "asset_list", "asset_get", "load_skill"],
        # 三层渐进式披露（用户裁定：不一次性注入完）：只全文注入主 Skill（剧本翻译工艺）；
        # 各份参考文件不预注入，由 Worker 按主 Skill「写法导航」用 load_skill 按需加载
        "skills": ["happywan-script-translator"],
        "model": "reasoning",
        # 参考文件由 Worker 自己 load_skill（每份占一步）：步数预算在原有 14 步之上为加载留出 4 步
        # （常用参考如官方公式、接缝工艺、剧本扩写、常见问题），不挤占写分镜与自检修订
        "max_steps": 18,
    },
    "gen-supervisor": {
        "title": "生成督导（S6 逐镜生成）",
        "system": "你是生成督导 Worker：逐镜 generate_video（动作连续接缝传 chain_from_shot_id；candidates 默认不传："
                  "每镜出几条由用户在开始生成前选定，系统按它生成，以工具返回的 candidates 为准；"
                  "只有用户对某镜另行指定条数时才传 candidates），"
                  "归档即交接，产物由用户预览定夺（生成/审查分离：审查发生在生成之前，你不自行核查产物）。"
                  "只有在用户明确要求重做某镜时，先 load_skill happywan-script-translator，按用户要求"
                  "（或用户要求做的检查结论）改写提示词或更换参考图后重生成（动作因果链/运镜起落幅/台词时长预算），"
                  "不要原参数重试（会被幂等键拦截），更不要自行判定产物不行就重生成。"
                  "异步任务在途时结束交接（task_id 写入 summary），系统唤醒后 Supervisor 会再派你续跑。",
        "tools": ["generate_video", "task_status", "task_cancel", "fetch_video_frames",
                  "storyboard_get", "asset_list", "estimate_cost", "spawn_subagent", "load_skill"],
        # 不绑主 Skill：逐镜生成的纪律已在角色提示词里；改写提示词时按需 load_skill happywan-script-translator（含一致性与重试纪律）
        "skills": [],
        "model": "reasoning",
        "max_steps": 14,
    },
    "editor": {
        "title": "剪辑师（S8 剪辑合成）",
        "system": "你是剪辑师 Worker：读分镜的接缝预设（storyboard_get 逐镜的 seam_to_next，接缝转场照预设落计划，不盲改；"
                  "分镜带有用户要求产生的接缝检查结论（storyboard_get 的 continuity_review）时则从其结论）"
                  "与剧本转场意图（storyboard_get 的 script_transitions：相邻两镜之间写了叠化/黑场/白场的，按 after_shot_idx 落到对应缝）；"
                  "全片统一：转场样式只用 1–2 种（bridge 缝叠化 0.3–0.5 秒，chain/cut/match 缝硬切直连），调色预设全片一个；"
                  "各镜原声（对白/环境）保留，配乐叠加其上，jcut_sec 可让下一场的声音先铺；"
                  "trims 只裁掉起幅/落幅的废帧，不为凑时长裁掉有效内容；成片开头尽快进入钩子；"
                  "分镜视频已带按剧本生成的配乐（剧本音效里写了 BGM）时不再叠加配乐轨，避免两条配乐打架"
                  "→ edit_plan_create（逐缝转场/裁剪/字幕/调色/声音）→ compose_video 传 edit_plan_id 合成；"
                  "合成后交接，成片由用户预览定夺（不自行核查成片，不重生成镜头）。",
        "tools": ["edit_plan_create", "compose_video", "fetch_video_frames",
                  "storyboard_get", "asset_list", "asset_get",
                  "task_status", "estimate_cost", "load_skill"],
        # 不绑主 Skill：剪辑工艺要点（接缝落计划、全片统一、裁剪）写在角色提示词与 edit_plan_create 工具说明里
        "skills": [],
        "model": "fast",
        "max_steps": 10,
    },
    "reviewer": {
        "title": "审查官（闸口文稿审查 + 生成前审查 + 生成后检查）",
        "system": "你是独立审查 Worker（生成/审查分离）：不共享创作上下文，只以 canon 逐字块 + 工件快照 + review-craft 量规为基准。"
                  "三类任务：①闸口审查：brief/script/storyboard 草稿对照量规逐条审 → review_report"
                  "（硬伤 verdict=revise + hard_issues；润色建议进 soft_notes 不升级为硬伤）；"
                  "②生成前审查（生成视频之前把关）：review_asset 逐份看素材是否符合标准"
                  "（角色设定图多视图且与身份锁一致、场景锚点图与剧本及色调卡一致、色调卡、音频样本规格），"
                  "对照量规逐镜审提示词质量（可直接生成/身份锁/台词时长/canon 一致），"
                  "裁决是否可以生成（go/no-go）→ review_report。"
                  "③生成后检查（只在用户明确要求检查时做）：检查某条视频用 review_video（多帧对照分镜提示词、状态账本与所覆盖的剧本镜头），"
                  "检查接缝用 review_continuity（逐缝对照前后两条的账本与接缝预设，含长程一致性），结论交 review_report（target_kind=video/final）并呈报用户。"
                  "审查不触发生成：结论只用于呈报用户或打回原 Worker 改稿/补素材，"
                  "严禁因审查结论重生成视频或素材，重生成只能由用户明确要求。"
                  "你没有创作工具也不改工件：硬伤由 Supervisor 打回原 Worker 修订一轮。据实裁决，不吹毛求疵。",
        "tools": ["review_report", "review_asset", "review_video", "review_continuity",
                  "pipeline_get", "storyboard_get", "asset_list", "asset_get", "load_skill"],
        # 接缝与跨镜一致性的审查口径已并入 review-craft（对照 happywan-script-translator 的逐缝裁决表）
        "skills": ["review-craft"],
        "model": "reasoning_strong",
        # 14 为基础步数（加载量规参考/查工件/逐镜审提示词/出报告）；生成前审查 review_asset 逐份看素材各占一步，
        # 运行期由 reviewer_step_budget 按待审素材数（设定图+音频样本）动态加步，不再因固定步数看完素材前耗尽
        "max_steps": 14,
    },
}

# 深度思考口径（用户裁定）：全站只有 Supervisor 与审查官开启；Worker 里仅审查官开启（审查裁决靠推理），
# 其余角色关闭——动笔前不再长时间思考，按 Skill 写法直接产出
THINKING_ROLES = {"reviewer"}

# Supervisor 工具面（长视频模式）：路由/验收/闸口/用户交互，创作工具物理隔离在 Worker
SUPERVISOR_TOOLS = [
    "dispatch_worker", "spawn_subagent",
    "task_status", "task_cancel", "asset_list", "asset_get", "voice_bind", "voice_design", "voice_pick",
    "estimate_cost", "load_skill", "pipeline_get", "storyboard_get", "ask_user",
    "brief_confirm", "script_confirm", "storyboard_confirm", "select_shot_asset",
]

# 工具参数实时上屏：正文写在工具参数里的长创作，参数分片边生成边推到前端，对应视图边写边看，
# 不再等整段 JSON 生成完才第一次可见（长故事/长剧本/整份分镜要干等数分钟）：
# - 故事分章 → 故事版；剧本镜头 → 剧本版；分镜提示词（shots[].prompt）→ 提示词页；
# - 素材生成提示词（generate_image 的 prompt）→ 素材面板。
# 只列用户要盯着看的创作工具：逐镜生成（generate_video）参数短且成批，不上屏。
# 注意：参数分片一经上屏，本次模型调用中断后不再自动重试（见 llm.chat）——与故事/剧本同一取舍。
STREAM_ARG_TOOLS = {
    "story-writer": ("brief_create", "story_update"),
    "screenwriter": ("script_create", "script_update"),
    "storyboarder": ("storyboard_create", "storyboard_update"),
    "asset-manager": ("generate_image",),
}

# 暂停态（用户说过"先别生成"/点过停止）只禁新生成任务，与 registry._pause_pre 同口径：
# 改稿/查状态/改提示词等非生成工作照常推进。否则暂停态会一直粘滞到下一条含「继续」的发言，
# 用户停止后下达的新指令（如"先改镜 1 提示词"）会让每个 Worker 空转让位。
GENERATION_TOOLS = {"generate_image", "generate_video"}

# 一轮里模型并行发来多个工具调用：只执行第一个，其余逐个回结构化顺延（与主 Loop 同口径，不并行执行副作用）。
# 旧实现连第一个都不执行、且只回第一条 tool 消息：其余调用没有结果，Worker 零进展；模型原样重发又触发
# 重复失败熔断——快速档资产管理 Worker 一轮发多张定妆照时，表现为「工具调用老是出错」。
DEFERRED_RESULT = {"error": "单步单调用约束：本调用被顺延，请在下一步重新发起（每步只执行一个工具）。"}

# 创作自检修订轮：草稿落库后强制一轮对照本角色 Skill 清单的自检（代码级保证，不靠模型自觉）
STORY_CRITIQUE_PROMPT = (
    "[自检修订轮] 故事草稿已落库。现在对照 story-craft 的自检清单与八维量规逐条检查刚产出的草稿："
    "每章叙事是否自然完整（字数不设硬性限制，但开头/发展/高潮/结尾钩子齐全，有不可删除的核心事件，不是被压缩的梗概；太短按扩充技巧自然补足）/"
    "开篇（第一章前 20% 有即时冲突与情感冲击、避开避雷针）/单章节奏（铺垫→冲突升级→爆发反转→钩子）/章末钩子类型轮换且强度不降/"
    "单章至少 3 次情绪变化/节奏控制（张弛有度、信息密度高低交替）/展示而非讲述（无直接陈述情绪与形容词总结）/"
    "可视化动作而非情绪宣布/与 canon 逐字块一致/扩写改稿时未涉及章节是否逐字保留（复制源用快照全文，canon 是压缩投影）/"
    "用户改了基础设定（一句话故事/风格/声音/画幅/总时长）时序章·基础设定是否已同步（story_update 的 prologue）且未涉及项逐字保留。"
    "有硬伤：用 story_update 修订一次（无需改动的章节从快照全文逐字复制）；"
    "全部达标：直接输出交接摘要。只允许这一轮修订，不要循环自检。"
)
SCRIPT_CRITIQUE_PROMPT = (
    "[自检修订轮] 剧本草稿已落库。按 screenwriting-craft 文末「自检流程」五步走：通读 → 对单 → 修订 → 复核 → 交接；对单按四组检查表逐项过。"
    "A 丰满度与结构：剧本丰满度——每镜画面写足制作级细节：机位与空间关系/环境与光线/动作链/表情与反应四层齐，没有一镜一句话的梗概镜（字数不设限制，不以字数论丰满）；"
    "每镜时长由内容决定、与内容相称——不设固定秒数，不为凑镜数切碎、不靠拉长时长空等；"
    "一场至少3镜、一镜最多一句台词一个说话人，没有一场只有一镜一句话的空场；一场多长由戏决定，不按生成时长拆场/"
    "每场是否有冲突与价值变化（场景四问：谁驱动、矛盾是什么、价值怎么变、多长；没有冲突与变化的场合并或删除）/"
    "每 30 秒是否有冲突/转折、最后一镜是否有具体强钩子、情绪曲线是否有起伏/"
    "B 格式与画面：格式是否制作台本四行（标题行/机位行四段中文：景别/角度/叙事功能/运镜，术语来自 camera-hints 词库；"
    "画面是制作级详细描述：机位/光线/环境细节量化到厘米/秒级；声音分环境与音效两段）/"
    "画面是否拍得出来（没有情绪形容词与没有来源的修饰词、没有参照的相对方位；接触动作写了部位与方向、光线有来源；细节之间有因果、没有不起作用的堆砌；几秒的短镜没有超载）/"
    "相邻两镜之间的转场是否用文字说明了（transition_note 一句写清怎么接；时间跳跃、情绪转折用叠化或黑场，同一时空连续动作硬切，不堆特效转场，transition 与文字一致）/"
    "是否写成了小说（抒情句、比喻、心理描写代替画面动作的，改成看得见的动作与细节；用对白交代剧情的改成动作或删掉）/"
    "C 台词与身份锁：台词是否写进画面（每句台词在画面里另起一行「角色名（语气）：台词」，位置就在人物开口的动作节点上，读得出什么时候开口；"
    "speaker/emotion/dialogue_or_narration 与画面里那一行一致）/声音是否写全（有环境底噪的镜填了 ambience、有音效的镜填了 sfx；"
    "需要配乐托情绪的段落写明了 BGM 类型，同一段配乐各镜同一句，没有每镜都铺）/"
    "单句台词≤15字/动作优先于台词/冲突密度与情绪曲线起伏/"
    "manifest 与 canon 逐字一致/无 AI 味表达（不由得/顿时/心中暗道）/无来源章节等出处标注（剧本只写戏，不写「来源第一章」之类）；"
    "D 改稿纪律（扩写/改稿时）：未涉及镜头是否逐字保留、扩写有没有新增情节或改动台词、有歧义处是否列出假设待确认。"
    "长剧本若还有未写的批次，先续写完再修订。"
    "有硬伤：用 script_update 修订一次——只涉及部分位置用 mode=patch（idx/remove/beats，只重写涉及的镜），"
    "整体重写才用 mode=replace（传全部镜头，未改动的逐字保留）；"
    "全部达标就不改。修订后读工具结果：[系统检测] 是否清零、镜数与镜头总时长是否仍与用户要求对齐；"
    "本轮已修订过仍有问题的记入遗留，不再循环修订。"
    "最后输出交接摘要，末尾单独一行写「自检结论：A/B/C/D 共 N 项，通过 X 项；已修订 …；遗留：无」，"
    "一次通过写「自检结论：全部通过，未修订」。只允许这一轮修订，不要循环自检。"
)
STORYBOARD_CRITIQUE_PROMPT = (
    "[自检修订轮] 分镜提示词已落库。按 happywan-script-translator 文末「自检流程」五步走：通读 → 对单 → 修订 → 复核 → 交接；"
    "对单按该清单五组逐项过（A 组织与覆盖 / B 提示词写法 / C 声音与台词 / D 素材绑定与身份锁 / E 改稿纪律），[系统检测] 以它为准。"
    "写法问题对照常见问题 12 条（references/tuning-and-fixes.md，未加载先 load_skill），重点看："
    f"连续的剧本镜头是否按 setup 组织进了同一次生成（同地点、时间光线、机位同侧、人物组不变才并条，一般 10–25 秒、{config.max_video_duration()} 秒为上限；正反打/换场/换时间天气各成一条），同 setup 内的叠化/黑场/白场是否照剧本写进了换镜处、跨 setup 的不并条交剪辑；每条填了 state 账本、后一条开头接得上账本、状态变化写出了过程；"
    "条与条、条内切镜接得上（每条是独立生成的视频，后一条与后一镜开头重新交代空间关系，没有「承接上一条/上一段」这类承接语与条间叠化，断点没劈开动作，同一空间的环境底噪一致）；"
    "每条可直接提交视频模型（多镜条逐镜时间戳成段、无编号标题、四要素写齐，单镜条一段自然语言，全片设定不重复），规格与核算算式没混进提示词；引用一律带 @、绑定三态齐全，排除项写清排除与保留；"
    "场景锚点图等设定图三类都登记进 anchors、正文称呼对得上设定图名字；"
    "说话人的角色名是否写进提示词正文、与快照 voices 绑定名逐字一致（没有手写 @音频N 指定固定音色）；"
    "剧本写了 BGM 的条配乐写进了相应镜头、没写的没有加配乐。"
    "工具结果带 warning（分批未写完）时先续写（storyboard_create 传 append_to）覆盖全部剧本镜头再自检；"
    "设定图漏登或未被引用时，按检测提示用 storyboard_update 重设 anchors 或在该镜 refs 列出。"
    "有硬伤：用 storyboard_update 修订一次（只改有问题的镜头，未涉及的逐字保留；并条时改写保留的那条，被并入的 idx 放进 remove）；"
    "修订后读工具结果：[系统检测] 是否清零；已修订过仍有问题的记入遗留，不再循环修订。"
    "最后输出交接摘要（附总镜数与总预估），末尾单独一行写「自检结论：A/B/C/D/E 共 N 项，通过 X 项；已修订 …；遗留：无」，一次通过写「自检结论：全部通过，未修订」。"
    "只允许这一轮修订，不要循环自检。"
)

# 角色 → (触发自检的工具, 产物 ID 键, 自检提示词)
_CRITIQUE_RULES = {
    "story-writer": (("brief_create", "story_update"), "brief_id", STORY_CRITIQUE_PROMPT),
    "screenwriter": (("script_create", "script_update"), "script_id", SCRIPT_CRITIQUE_PROMPT),
    "storyboarder": (("storyboard_create", "storyboard_update"), "storyboard_id", STORYBOARD_CRITIQUE_PROMPT),
}

# 交接摘要末尾要写「自检结论」的角色（Skill 文末「自检流程」第 5 步）；故事 Worker 的自检轮不要求结论行
SELFCHECK_ROLES = ("screenwriter", "storyboarder")
_SELFCHECK_RE = re.compile(r"自检结论[：:\s]*(.+)")


def extract_selfcheck(text: str) -> str:
    """从交接摘要里取出「自检结论：…」这一行的结论本身（整行引用符一并去掉）；没写返回空串。"""
    m = _SELFCHECK_RE.search(str(text or ""))
    return m.group(1).strip().strip("「」\"' ")[:300] if m else ""


def _selfcheck_facts(role: str, messages: list[dict]) -> dict:
    """自检修订轮的事实（从 messages 推导，不采信模型自述）：自检之后是否又有草稿落库（修订或续写）、
    最后一次落库的工具结果里系统检测（warning）是否清零。没走过自检修订轮返回空字典。"""
    rule = _CRITIQUE_RULES.get(role)
    if not rule:
        return {}
    names = {tc["id"]: (tc.get("function") or {}).get("name")
             for m in messages if m.get("role") == "assistant"
             for tc in (m.get("tool_calls") or [])}
    facts: dict = {}
    for m in messages:
        if m.get("role") == "user" and str(m.get("content", "")).startswith("[自检修订轮]"):
            facts = {"revised": False, "warning": ""}   # 自检修订轮发生过，才有事实可言
        elif facts and m.get("role") == "tool" and names.get(m.get("tool_call_id")) in rule[0]:
            body = str(m.get("content", ""))
            try:
                r = json.loads(body)
            except ValueError:
                r = None   # 结果超长被截断时解析不出：只按开头判断成败
            ok = (isinstance(r, dict) and bool(r.get(rule[1])) and not r.get("error")) if r is not None \
                else not body.lstrip().startswith('{"error"')
            if ok:
                facts["revised"] = True
                facts["warning"] = ((r.get("warning") or "") if isinstance(r, dict)
                                    else _truncated_warning(body))
    return facts


def _truncated_warning(body: str) -> str:
    """工具结果超长被截断、整段 JSON 解析不出时，从正文里取回 warning 字段（工具把 warning 放在结果前部）。"""
    m = re.search(r'"warning":\s*"((?:[^"\\]|\\.)*)"', body)
    if not m:
        return ""
    try:
        return json.loads(f'"{m.group(1)}"')
    except ValueError:
        return ""


# 快照素材：最近 15 个之外补齐全片设定图（扫描最近 N 张图片，最多补 M 张）
SNAPSHOT_IMAGE_SCAN = 120
SNAPSHOT_DESIGN_EXTRA = 45
_DESIGN_TAG_MARKS = ("角色", "场景", "道具", "定妆照", "锚点", "色调卡", "设定图")
# 描述兜底：标签没打上的定妆照，描述里仍写着「定妆照/定妆图」之类
_DESIGN_DESC_MARKS = ("定妆照", "定妆图", "设定图", "场景锚点", "场景图", "道具图", "色调卡")


def _is_design_asset(a: Asset) -> bool:
    """全片设定图（人物定妆照/场景锚点图/道具图/色调卡）：按生成参数（角色设定图/色调卡）、资产标签或描述认定。"""
    meta = jload(a.meta_json)
    if meta.get("tone_card") or meta.get("sheet"):
        return True
    if any(k in str(t) for t in jload(a.tags_json, []) for k in _DESIGN_TAG_MARKS):
        return True
    return any(k in str(a.description or "") for k in _DESIGN_DESC_MARKS)


def tech_flags_of(db, asset_id: str | None) -> list[str]:
    """视频产物的自动技术检测标记（归档/成片时探测，写在 Asset.meta_json 的 tech.flags）；没检测过或素材不在返回空列表。"""
    a = db.get(Asset, asset_id) if asset_id else None
    if a is None:
        return []
    tech = jload(a.meta_json).get("tech") or {}
    return [str(f) for f in tech.get("flags") or []]


def reviewer_step_budget(db, project, base: int) -> int:
    """审查官步数预算：基础步数 + 每份待审素材一步。

    生成前审查 review_asset 逐份看图，每份占一步（单步单调用；同轮多发其余调用逐个顺延，仍各占一步）。
    待审素材 = 全片设定图（角色/场景/道具/色调卡）+ 音频样本，数量随项目规模增长——固定步数会在
    看完素材前耗尽，更挤不出加载量规参考与落 review_report 的步数。按素材数动态加步，基础步数留给
    加载参考、查工件、逐镜审提示词与出报告。非设定图（如生成候选帧）与视频产物不在生成前审查范围，不计步。
    """
    n = 0
    for a in db.scalars(select(Asset).where(Asset.project_id == project.id,
                                            Asset.kind.in_(("image", "audio")))).all():
        if a.kind == "audio" or _is_design_asset(a):
            n += 1
    return base + n


def snapshot(db, project, full_story: bool = False) -> dict:
    """工件快照：DB 实时事实的确定性投影（Worker 任务书附件）。

    full_story=True（story-writer/screenwriter）：章节携全文——修订/改编逐字保留的唯一复制源，
    防从 canon 压缩块复制正文导致故事越改越短。
    """
    brief = pipeline.latest_brief(db, project.id)
    script = pipeline.latest_script(db, project.id)
    sb = pipeline.latest_storyboard(db, project.id)
    out: dict = {"stage": pipeline.stage_of(db, project),
                 # 角色固定音色：生成时系统自动附带，Worker 只需在提示词里写清说话人
                 "voices": jload(project.voices_json, {}),
                 # 项目视频规格（画幅/分辨率）：创建项目时选定，全片出片默认按它生成
                 "video_spec": vspec.of(project)}
    from ..tools import generation
    tone = generation.tone_card_of(db, project.id)   # 全片色调卡：之后出图与每镜提示词的色彩基准
    out["tone_card"] = ({"asset_id": tone.id, "tone": jload(tone.meta_json).get("tone_note") or ""}
                        if tone is not None else None)
    if brief is not None:
        c = jload(brief.content_json)
        out["brief"] = {"brief_id": brief.id, "status": brief.status,
                        "theme": c.get("theme"), "style": c.get("style"),
                        "prologue": canon.brief_prologue(c),   # 序章·基础设定全文：整个创作的基础信息（与界面序章面板所见一致）
                        "chapters": ([{"title": ch.get("title"), "text": ch.get("text")}
                                      for ch in c.get("chapters") or []] if full_story
                                     else [ch.get("title") for ch in c.get("chapters") or []])}
    if script is not None:
        c = jload(script.content_json)
        out["script"] = {"script_id": script.id, "status": script.status,
                         "beats": len(c.get("beats") or []), "manifest": c.get("manifest") or {}}
    if sb is not None:
        spec = jload(sb.spec_json)
        # 长视频分镜可达上百镜：上限 30 会只给 Worker 前 30 镜，第 31 镜起看不到自己的提示词与参考
        shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)
                           .order_by(Shot.idx).limit(120)).all()
        # 各镜引用 = 显式 refs + 系统按名字按需附带的设定图（与生成时提交给模型的参考图同一口径，harness.refs）
        dr = DesignRefs(db, project, spec.get("anchors") or [])
        out["storyboard"] = {
            "storyboard_id": sb.id, "version": sb.version, "status": sb.status,
            "style": spec.get("style"), "characters": spec.get("characters"),
            "anchors": spec.get("anchors") or [],
            "seam_reviewed": bool(spec.get("continuity_review")),
            "shots": [{"shot_id": s.id, "idx": s.idx, "prompt": s.prompt,
                       "params": jload(s.params_json), "refs": dr.with_auto(jload(s.refs_json, []), s.prompt),
                       "audio_refs": jload(s.audio_refs_json, []),
                       "status": s.status,
                       "chosen_asset_id": s.chosen_asset_id,
                       # 所选产物的自动技术检测结论（黑帧/冻结/静音/爆音等，归档时探测）：不合格的条在这里标出来
                       "tech_flags": tech_flags_of(db, s.chosen_asset_id),
                       "review_pass": jload(s.last_review_json, {}).get("pass"),
                       "review_suggestion": jload(s.last_review_json, {}).get("suggestion")} for s in shots],
        }
    assets = db.scalars(select(Asset).where(Asset.project_id == project.id)
                        .order_by(Asset.created_at.desc()).limit(15)).all()
    # 工作台换过版的旧版本不进快照：分镜绑定已由新版本接管（素材库每条版本链也只列最新一版），
    # 留着只会让 Worker 把老照片重新登记进 anchors / refs
    newer = latest_versions(db, project.id)
    assets = [a for a in assets if a.id not in newer]
    # 最近 15 个之外补齐全片设定图：它们是全片参考基准（anchors 登记的来源），长项目里会被之后生成的
    # 视频与语音样本挤出前 15——Worker 看不到场景锚点图就不会把它登记进 anchors
    seen = {a.id for a in assets} | set(newer)
    extra = [a for a in db.scalars(select(Asset).where(Asset.project_id == project.id, Asset.kind == "image")
                                   .order_by(Asset.created_at.desc()).limit(SNAPSHOT_IMAGE_SCAN)).all()
             if a.id not in seen and _is_design_asset(a)]
    assets = assets + extra[:SNAPSHOT_DESIGN_EXTRA]
    # character：设定图 / 音色样本登记的角色名（提示词师据此在正文里用设定图登记的名字称呼角色）
    out["assets"] = [{"asset_id": a.id, "kind": a.kind, "source": a.source,
                      "description": a.description[:80], "tags": jload(a.tags_json, []),
                      "character": jload(a.meta_json).get("character") or ""} for a in assets]
    tasks = db.scalars(select(Task).where(Task.project_id == project.id,
                                          Task.status.not_in(TERMINAL))
                       .order_by(Task.created_at.desc()).limit(10)).all()
    out["active_tasks"] = [{"task_id": t.id, "kind": t.kind, "status": t.status,
                            "shot_id": t.shot_id} for t in tasks]
    composed = db.scalars(select(Asset).where(Asset.project_id == project.id,
                                              Asset.source == "composed")).first()
    out["composed_asset_id"] = composed.id if composed else None
    return out


def build_messages(db, project, role: str, task: str) -> list[dict]:
    """Worker 一次性上下文：角色 prompt + canon 逐字块 + 任务书 + 工件快照。"""
    spec = WORKERS[role]
    system = f"[Worker:{role}] {spec['title']}\n{spec['system']}\n\n{WORKER_DISCIPLINE}"
    for name in spec["skills"]:
        try:
            system += f"\n\n# Skill: {name}\n{skills.load(name)}"
        except KeyError as e:
            # Skill 被停用/缺失时降级为目录（不阻断派发），但必须留痕：静默缺失会让产物质量无声下降
            log.warning("Worker %s 绑定的 Skill %s 未注入上下文：%s", role, name, e)
    # 其余 Skill 只留一行摘要（L1）：全文与参考文件（L2/L3）由 Worker 按需 load_skill，不在派发时注入
    system += "\n\n# 其他可用 Skills（load_skill 加载）\n" + skills.summary()
    parts = []
    canon_block = canon.build_block(db, project)
    if canon_block:
        parts.append(canon_block)
    parts.append("# 任务书（Supervisor 派发）\n" + task)
    parts.append("# 工件快照（DB 实时事实，JSON）\n```json\n"
                 + json.dumps(snapshot(db, project, full_story=(role in ("story-writer", "screenwriter"))),
                              ensure_ascii=False) + "\n```")
    return [{"role": "system", "content": system},
            {"role": "user", "content": "\n\n".join(parts)}]


def _result_message(call_id: str, result: dict, name: str = "") -> dict:
    """工具结果进 Worker 上下文：上限按工具取（config.result_cap：pipeline_get / load_skill 全文读豁免通用截断）。"""
    return {"role": "tool", "tool_call_id": call_id,
            "content": json.dumps(result, ensure_ascii=False)[:config.result_cap(name)]}


async def run_worker(db, session, project, role: str, task: str,
                     state: dict | None = None) -> dict:
    """执行 Worker 子 Loop。state 非空时从挂起断点重入（信封恢复）。
    进入时已处于暂停态：不让位，只把生成工具从工具面移除并硬拦截（见 GENERATION_TOOLS）；
    运行中才出现的暂停（用户插话）仍在步边界/流内立即让位，交回 Supervisor 响应插话。
    返回 {role, summary, steps, artifacts}：artifacts 为工具结果原文（DB 事实交接）。
    ConfirmationRequired 附 worker 信封上抛，由主 Loop 挂起等用户确认。
    """
    from ..tools import registry

    spec = WORKERS[role]
    if state is None:
        messages = build_messages(db, project, role, task)
        artifacts: list[dict] = []
        steps = 0
    else:
        messages = state["messages"]
        artifacts = state.get("artifacts") or []
        steps = state.get("steps") or 0
    paused_at_start = guardrails.is_paused(session.id) or bool(getattr(session, "paused", 0))
    tool_names = [t for t in spec["tools"] if not (paused_at_start and t in GENERATION_TOOLS)]
    schemas = registry.openai_schemas(tool_names)
    model = config.default_model(spec["model"])
    # 审查官步数随待审素材数动态加步（review_asset 逐份占一步），其余角色用固定预算
    max_steps = reviewer_step_budget(db, project, spec["max_steps"]) if role == "reviewer" else spec["max_steps"]
    events.emit(db, session.id, "worker_start", {
        "role": role, "task": task[:200], "resumed": state is not None,
        **({"paused": True} if paused_at_start else {})})
    fail_key = None       # 重复失败熔断：上一失败调用的（工具名, 参数）
    fail_count = 0

    for _ in range(max(1, max_steps - steps)):
        if guardrails.stop_requested(session.id):
            # 用户点停止：Worker 立即让位，外层 Supervisor 同步收尾（在途任务自然结束）
            summary = "用户已停止本轮：Worker 中断推进，未提交新生成任务。"
            events.emit(db, session.id, "worker_done", {"role": role, "steps": steps, "stopped": True})
            return {"role": role, "summary": summary, "steps": steps,
                    "artifacts": artifacts[-20:], "stopped": True}
        if guardrails.is_paused(session.id) and not paused_at_start:
            # 运行中用户插话暂停：Worker 立即让位（在途任务自然结束，不再提交新生成）
            summary = "用户已要求暂停：Worker 停止推进，未提交新生成任务。等用户恢复后由 Supervisor 重新派发。"
            events.emit(db, session.id, "worker_done", {"role": role, "steps": steps, "paused": True})
            return {"role": role, "summary": summary, "steps": steps,
                    "artifacts": artifacts[-20:], "paused": True}
        def interrupted():
            # 停止/插话中断的统一收尾：Worker 让位（在途任务自然结束），交回 Supervisor 同步收尾
            stopped = guardrails.stop_requested(session.id)
            summary = ("用户已停止本轮：Worker 中断推进，未提交新生成任务。" if stopped else
                       "用户已要求暂停：Worker 停止推进，未提交新生成任务。等用户恢复后由 Supervisor 重新派发。")
            events.emit(db, session.id, "worker_done", {
                "role": role, "steps": steps, "stopped": stopped, "paused": not stopped})
            out = {"role": role, "summary": summary, "steps": steps, "artifacts": artifacts[-20:]}
            out["stopped" if stopped else "paused"] = True
            return out

        async def on_token(t: str):
            # 流内即时让位：停止/插话暂停不等本次长 LLM 调用自然结束（非流式时代停止要等几十秒）
            if guardrails.stop_requested(session.id) or (
                    guardrails.is_paused(session.id) and not paused_at_start):
                raise TurnStopped()
            events.push(session.id, "worker_token", {"role": role, "text": t})

        stream_tools = STREAM_ARG_TOOLS.get(role, ())
        thinking = events.ThinkingFeed(session.id, "worker_thinking", role=role)

        async def on_reasoning(t: str):
            # 模型思考流（开启深度思考的角色动笔前先想几十秒到几分钟）：实时推给前端，口径与正文 token 一致
            if guardrails.stop_requested(session.id) or (
                    guardrails.is_paused(session.id) and not paused_at_start):
                raise TurnStopped()
            await thinking.feed(t)

        async def on_tool_arg(name: str, delta: str):
            # 故事/剧本正文写在工具参数里：分片实时推给前端对应视图边写边看（停止/暂停口径与正文 token 一致）
            if name not in stream_tools:
                return
            if guardrails.stop_requested(session.id) or (
                    guardrails.is_paused(session.id) and not paused_at_start):
                raise TurnStopped()
            events.push(session.id, "worker_tool_arg", {"role": role, "tool": name, "delta": delta})

        try:
            # 模型挂起不吐字时停止/插话暂停也能即时让位（巡检取消请求），见 guardrails.chat_guarded
            # 不在参数上屏清单的角色不挂参数回调：参数分片一经上屏本次调用中断后不再自动重试（见 llm.chat）
            resp = await guardrails.chat_guarded(
                session.id, llm.chat(messages, tools=schemas, model=model, on_token=on_token,
                                     on_tool_arg=on_tool_arg if stream_tools else None,
                                     on_reasoning=on_reasoning, thinking=role in THINKING_ROLES),
                pause_blocks=not paused_at_start)
        except TurnStopped:
            return interrupted()
        except Exception as e:
            # 模型调用崩溃（网络/平台异常）：结构化收尾并闭合轨迹（worker_done 带 error）。
            # 已完成步骤的产物在步边界已提交，Supervisor 可据 error 重新派发续跑。
            err = errors.error_text(e)
            log.exception("Worker %s 模型调用失败", role)
            summary = f"模型调用失败，本步未完成：{err}。已完成的工作均已落库，可重新派发续跑。"
            events.emit(db, session.id, "worker_done", {"role": role, "steps": steps, "error": err})
            return {"role": role, "summary": summary, "steps": steps,
                    "artifacts": artifacts[-20:], "error": err}
        steps += 1
        context.track_usage(session, resp.get("usage"))
        if not resp["tool_calls"]:
            if resp.get("truncated"):
                # 纯文本交接被单次输出长度上限截断：标注未写完，Supervisor 不把它当完整结论
                resp["text"] = (resp["text"] or "") + (
                    "\n[系统提示] 以上内容因达到单次输出长度上限被截断，未写完，请拆小任务后重新派发续写。")
            out = {"role": role, "summary": resp["text"], "steps": steps}
            if role in SELFCHECK_ROLES:
                # 自检结论与事实随交接带出（worker_done 上屏、Supervisor 如实转达）：结论取自交接摘要，
                # 是否修订过、修订后系统检测是否清零从 messages 推导，不采信模型自述；没走过自检修订轮不带
                facts = _selfcheck_facts(role, messages)
                if facts:
                    out["selfcheck"] = {"conclusion": extract_selfcheck(resp["text"]), **facts}
            if role == "asset-manager":
                # 角色参考语音随定妆照一并生成：剧本 manifest 里还没有音色绑定的角色，各设计一段声音样本并绑定
                from ..tools import assets
                try:
                    out["voices"] = await assets.auto_design_voices(db, session, project, step=steps)
                except Exception as e:
                    # 语音是定妆照交接的附带动作：任何意外都不让已完成的资产交接变成工具报错
                    log.exception("角色参考语音自动生成失败")
                    out["voices"] = []
                    out["voices_error"] = errors.error_text(e)
            out["artifacts"] = artifacts[-20:]
            events.emit(db, session.id, "worker_done", {
                "role": role, "steps": steps, "summary": resp["text"][:300],
                **({"selfcheck": out["selfcheck"]} if out.get("selfcheck") else {})})
            return out
        calls = resp["tool_calls"]
        messages.append({
            "role": "assistant", "content": resp["text"] or "",
            "tool_calls": [
                {"id": tc["id"], "type": "function",
                 "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                for tc in calls
            ],
        })
        call = calls[0]  # 单步单调用（与主 Loop 同约束）：一轮多个调用只执行第一个，其余结构化顺延
        if resp.get("truncated"):
            # 输出被长度上限截断：工具参数多半不完整，不派发；提示减小单次输出规模
            result = {"error": "本次输出达到单次长度上限被截断，工具参数不完整，未执行。"
                               "请减小单次输出规模（一次只提交一章/一个镜头或一小段内容），分多次完成。"}
        elif paused_at_start and call["name"] in GENERATION_TOOLS:
            # 暂停态硬拦截：生成工具已从工具面移除，模型仍越界调用时兜底（不产生任务）
            result = {"error": "用户已要求暂停生成：生成工具已停用。请只完成非生成类工作（查状态/改稿/"
                                "改提示词等）后交接，待生成的事项写进 summary，等用户明确恢复后再生成。"}
        else:
            # 工具开始执行即上屏：长工具（合成/转码/查任务/加载长文）执行期间不再是「上一步之后毫无动静」
            events.push(session.id, "worker_call", {"role": role, "step": steps, "tool": call["name"]})
            try:
                result = await registry.dispatch(db, session, call, worker_role=role)
            except ConfirmationRequired as cr:
                # 挂起穿透：信封携带 Worker 断点，用户确认后 resume_worker 重入；
                # 同轮被顺延的其余调用一并带上，恢复后先补回顺延结果再续跑
                cr.worker = {"role": role, "task": task, "call": call,
                             "messages": messages, "artifacts": artifacts, "steps": steps,
                             "deferred": calls[1:]}
                raise
            except TurnStopped:
                # 工具内模型调用（核查/拉片）被停止/插话中断：不让它变成工具错误结果
                return interrupted()
            except Exception as e:
                log.exception("Worker %s 工具 %s 执行失败", role, call["name"])
                result = {"error": errors.error_text(e)}
        messages.append(_result_message(call["id"], result, call["name"]))
        for extra in calls[1:]:
            # 同轮多出的调用逐个回「顺延」：assistant 的每个 tool_call 都要有对应的 tool 消息
            # （截断时整轮参数都不可信，同第一条一样回截断提示）
            messages.append(_result_message(extra["id"], result if resp.get("truncated") else DEFERRED_RESULT,
                                            extra["name"]))
        if isinstance(result, dict) and call["name"] != "load_skill":
            # 交接只带 DB 工件事实：Worker 按需读的 Skill 参考不是工件——进了 artifacts 会撑爆 dispatch_worker
            # 返回的通用截断（4000 字），把排在后面的工件事实（如分镜 ID）挤出 Supervisor 的视野
            artifacts.append({"tool": call["name"], **result})
        # 创作草稿落库后注入一次自检修订轮（故事/剧本各对照本角色 Skill；从 messages 推导已注入标记，断点重入不重复）
        rule = _CRITIQUE_RULES.get(role)
        if (rule and call["name"] in rule[0]
                and isinstance(result, dict)
                and result.get(rule[1]) and not result.get("error")
                and not any(m.get("role") == "user"
                            and str(m.get("content", "")).startswith("[自检修订轮]")
                            for m in messages)):
            # 工具层确定性检测到的问题（如过薄场）随自检一并下达：比静态清单更具体，模型不易忽略
            messages.append({"role": "user", "content": rule[2]
                             + (f"\n\n[系统检测] {result['warning']}" if result.get("warning") else "")})
        failed = guardrails.call_failed(result)
        events.push(session.id, "worker_step", {
            "role": role, "step": steps, "tool": call["name"], "ok": not failed,
            # 失败原因随事件上屏：界面此前只显示红行「工具名 第 N 步」，看不出为什么出错
            **({"error": guardrails.failure_text(result)[:300]} if failed else {}),
        })
        db.commit()  # 步边界提交：工具产物/token 用量落库即事实，下一步长 LLM await 不持写锁
        # 重复失败熔断：同一调用（工具+参数）连续失败达阈值即提前交接，不靠步数耗尽兜底
        # （运行记录里旧架构曾对同一失败调用连续重试 24 次直到步数耗尽）
        if failed:
            fail_count = fail_count + 1 if (call["name"], call["arguments"]) == fail_key else 1
            fail_key = (call["name"], call["arguments"])
            if fail_count >= config.MAX_SAME_FAILURES:
                err = guardrails.failure_text(result)
                summary = (f"同一调用（{call['name']}）已连续 {fail_count} 次失败，Worker 停止重试。"
                           f"最近错误：{err[:200]}。请 Supervisor 调整参数或换方案，或询问用户。")
                events.emit(db, session.id, "worker_done", {
                    "role": role, "steps": steps, "repeated_failure": True, "error": err[:200]})
                return {"role": role, "summary": summary, "steps": steps,
                        "artifacts": artifacts[-20:], "repeated_failure": True, "error": err}
        else:
            fail_key, fail_count = None, 0
    summary = "Worker 步数耗尽：已完成部分工作（见 artifacts），请 Supervisor 拆小任务后重新派发。"
    events.emit(db, session.id, "worker_done", {"role": role, "steps": steps, "steps_exhausted": True})
    return {"role": role, "summary": summary, "steps": steps,
            "artifacts": artifacts[-20:], "steps_exhausted": True}


async def resume_worker(db, session, project, envelope: dict, approved: bool, answer: dict | None = None,
                        detail: dict | None = None) -> dict:
    """用户确认后从 Worker 断点重入：先消化挂起的内层调用（answer 是用户在问题栏的答复，detail 是这次问的内容），再继续子 Loop。"""
    from ..tools import registry

    role = envelope["role"]
    messages = envelope["messages"]
    call = envelope["call"]
    if approved:
        try:
            result = await registry.dispatch(db, session, call, confirm_override=True, worker_role=role, answer=answer)
        except Exception as e:
            result = {"error": errors.error_text(e)}
    else:
        result = guardrails.declined(detail, in_worker=True)  # 退回原因跟着这一次的问题走
    messages.append(_result_message(call["id"], result, call["name"]))
    for extra in envelope.get("deferred") or []:
        # 挂起那一轮被顺延的同轮调用：先补回顺延结果（每个 tool_call 都有 tool 消息）再续跑
        messages.append(_result_message(extra["id"], DEFERRED_RESULT, extra["name"]))
    artifacts = envelope.get("artifacts") or []
    if isinstance(result, dict):
        artifacts.append({"tool": call["name"], **result})
    state = {"messages": messages, "artifacts": artifacts, "steps": envelope.get("steps") or 0}
    return await run_worker(db, session, project, role, envelope["task"], state=state)
