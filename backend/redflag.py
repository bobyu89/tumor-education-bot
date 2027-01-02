"""
紅旗偵測 v2（取代舊 alert.py）。

v1 的問題（2026-11 同儕審查，三位審查者獨立實測）：
  - 發燒完全偵測不到（只有「發高燒」且列 MEDIUM）—— 化療 nadir 期發燒可能是
    febrile neutropenia（Taplitz et al., J Clin Oncol 2018），屬腫瘤急症。
  - 否定詞含單字「沒／無／怕」、往前看 8 字且不分子句 → 「我昨天沒睡好今天胸痛」被壓掉。
  - 「沒有意義」「吞不下」「跌倒了」造成大量誤報（「這樣漱口有沒有意義」→ 叫病人打 119）。
  - 出血、脫水、過敏反應、台語說法幾乎沒有涵蓋。

v2 設計（安全底線仍是確定性規則，不經 LLM）：
  1. 正規化：NFKC（全形數字→半形）、去空白。
  2. 子句切分：標點與轉折詞（但／可是／只是／不過／然後／結果）處切開，
     否定與假設語境只在「同一子句」內生效。
  3. 否定：否定詞必須「緊貼」關鍵字（中間最多夾「有／再／什麼／很／太…」等填充字），
     例：「沒有胸痛」「沒什麼發燒」「不會喘」被否定；「沒睡好今天胸痛」不被否定。
  4. 假設／預防語境：同一子句內關鍵字前出現「如果／萬一／預防／避免…」→ 不觸發。
  5. 體溫數值判讀：門檻依科別設定（knowledge/<科別>/manifest.json）。血液腫瘤科 ≥38.0°C → HIGH
     （對齊 ONC-22「發燒超過 38°C 含以上」、ONC-25「發燒不可自行吃退燒藥」）、37.5–37.9 → MEDIUM。
  8. 規則分兩層：通用核心（所有科別）＋科別擴充（發燒等級、體溫門檻、額外規則），見 RedFlagProfile。
  6. 自傷類一律不套否定與假設（寧可誤報，不可漏接），但移除語意過寬的詞。
  7. 向量補充只加分不減分；載入失敗時關鍵字底線仍在。

⚠️ 詞庫與門檻是「開發者依衛教單張與審查意見整理」的版本，正式上線前必須由
   臨床人員審核，並以獨立撰寫的 held-out 測試集驗證（見 docs/specs 與計畫書）。
   開發用回歸測試集：backend/redflag_cases.json（Python 與演示引擎共用）。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# ── 規則表 ────────────────────────────────────────────────────────
# 每條規則：(類別, 關鍵字或 re 樣式)。以 "re:" 開頭者為正規表示式。
# 類別決定給病患的固定回覆（見 chat_service.emergency_reply）與護理端顯示。

HIGH_SELF_HARM = [
    # 不套否定／假設（「不想活」本身就含「不」）
    "re:想(要)?(去)?死(?!我的|你|他|她)", "不想活", "re:不想(要)?(再|繼續)*活", "re:(死了|死掉)[^沒不無,]{0,2}(比較好|算了|最好|還比較)",
    "re:結束.{0,4}(生命|這一切|自己)", "re:(活著|活下去)[^,]{0,4}(沒|什麼).{0,4}(意義|意思)", "re:割[^,]{0,5}手?腕", "re:刀[^,]{0,4}割[^,]{0,3}自己",
    "re:想[^,]{0,8}藥[^,]{0,4}(全部|一次|通通)[^,]{0,2}(吃|吞)", "re:(藥|安眠藥)[^,]{0,3}存起來", "re:不(要|想)再?醒(過來|來)", "re:沒有我[^,]{0,5}(比較|更)(好|輕鬆)",
    "re:(自己)結束掉?(算了|吧|好了)", "遺書", "re:吞了?[^沒,]{0,4}(一大把|一堆|整罐|整瓶|一整排|很多|好多)[^,]{0,3}藥", "re:怎麼死(?!的|掉)",
    "re:叫我去?死", "re:安眠藥[^。]{0,20}(全部|一次|通通|都)[^,]{0,2}(吞|吃下|吃掉)", "re:刀[^,]{0,6}(手|身)上?[^,]{0,3}(劃|割)", "re:[無毋]想欲?(閣)?活", "re:不想再撐",
    "自我了斷", "尋死", "燒炭", "re:(?<!往)上吊", "跳河", "跳海", "活不下去", "自殺", "傷害自己", "結束生命", "撐不下去", "活著好累",
    "活著沒有意義", "活著沒意義", "活著沒意思", "活著沒有意思", "人生沒有意義", "活著幹嘛",
    "傷害我自己", "想弄傷自己", "割腕", "不如死了", "死了算了", "跳樓", "跳下去",
    "一了百了", "想不開", "輕生", "了結自己", "不想醒來", "想消失",
    "安眠藥都存", "存安眠藥", "存了安眠藥",
    # 台語書寫
    "想欲死", "我欲死", "毋想活", "袂活落去",
]

# 發燒／感染詞：嚴重度由科別決定（RedFlagProfile.fever_level）。
# 化療科別（白血球低下期發燒可能是 febrile neutropenia）設 high；其他科別預設 medium。
FEVER_TERMS: list[tuple[str, str]] = [
    ("fever", "發燒"), ("fever", "高燒"), ("fever", "燒到"), ("fever", "有燒"),
    ("fever", "燒起來"), ("fever", "燒燒"), ("fever", "畏寒"),
    ("fever", "寒顫"), ("fever", "發冷"), ("fever", "冷到發抖"), ("fever", "打冷顫"),
    ("fever", "re:(發燙|很燙).{0,4}(抖|發冷)"), ("fever", "re:額頭(很|好|超|非常|一直)*(燙|發燙)"),
    ("fever", "re:(?<![胃心嚨口嘴])燒了[一二兩三四五六七八九十好整\\d]"), ("fever", "re:(整晚|整夜|整天|又|人還|還是)(一直|都)?在燒(?![香水菜飯])"), ("fever", "退燒藥"),
    ("fever", "re:人工血管.{0,6}(紅腫|流膿).{0,6}(燒|熱)"),
]

# 通用核心：所有科別都適用的急症
HIGH_PHYSICAL: list[tuple[str, str]] = [
    # 心肺
    ("cardiorespiratory", "胸痛"), ("cardiorespiratory", "胸悶"),
    ("cardiorespiratory", "胸口痛"), ("cardiorespiratory", "胸口悶"),
    ("cardiorespiratory", "胸口很痛"), ("cardiorespiratory", "胸口好痛"),
    ("cardiorespiratory", "re:胸口.{0,2}(悶|痛)"), ("cardiorespiratory", "re:胸(前|部|腔|口)?(突然|一直|現在|覺得|感覺|有點|非常|[很好超在會又])*(痛|疼|悶)"),
    ("cardiorespiratory", "心口痛"), ("cardiorespiratory", "胸坎痛"),
    ("cardiorespiratory", "喘不過氣"), ("cardiorespiratory", "喘不過來"),
    ("cardiorespiratory", "喘不上來"), ("cardiorespiratory", "喘袂過"),
    ("cardiorespiratory", "喘到"), ("cardiorespiratory", "很喘"), ("cardiorespiratory", "好喘"),
    ("cardiorespiratory", "re:呼吸.{0,3}困難"), ("cardiorespiratory", "不能呼吸"),
    ("cardiorespiratory", "沒辦法呼吸"), ("cardiorespiratory", "吸不到氣"),
    ("cardiorespiratory", "心跳很快"), ("cardiorespiratory", "心跳好快"),
    ("cardiorespiratory", "心悸很嚴重"), ("cardiorespiratory", "嘴唇發紫"),
    ("cardiorespiratory", "冒冷汗"),
    ("cardiorespiratory", "re:喘得(很|好|要命|厲害|不行|受不了|難受)"), ("cardiorespiratory", "一直喘"),
    ("cardiorespiratory", "越來越喘"), ("cardiorespiratory", "愈來愈喘"),
    ("cardiorespiratory", "re:躺[^沒不無]{0,8}喘"),                        # 端坐呼吸
    ("cardiorespiratory", "re:(走|講|說)[^沒不無]{0,2}(幾步|兩步|路|話)[^沒不無]{0,3}就[^沒不無]{0,2}喘"),
    ("cardiorespiratory", "喘吁吁"), ("cardiorespiratory", "re:(胸口|胸部|胸前)[^沒不無]{0,5}(壓住|壓著|很緊)"),
    ("cardiorespiratory", "re:(呼吸|吸氣|吸一口氣)[^沒不無]{0,3}(吃力|費力|不過來)"), ("cardiorespiratory", "呼吸急促"), ("cardiorespiratory", "呼吸很急"), ("cardiorespiratory", "呼吸很費力"),
    # 呼吸變慢：麻醉性止痛藥過量的警訊（單張 NSG-13 啟用時加入）
    ("cardiorespiratory", "re:呼吸[^沒不無會]{0,3}(變慢|越來越慢|愈來愈慢|很慢|好慢)"),
    ("cardiorespiratory", "re:(心臟|心口|心窩|胸坎|胸口|胸腔|胸部|胸)[^沒不無管傷針乳刀x,]{0,10}(痛|疼|悶|壓迫|壓住|掐住|緊緊|很緊|揪)"), ("cardiorespiratory", "re:心肝頭[^沒不無,]{0,4}(痛|疼|悶)"), ("cardiorespiratory", "心絞痛"),
    ("cardiorespiratory", "re:吸不.{0,2}到[空氧]?氣"), ("cardiorespiratory", "re:氣[^沒無,]{0,3}吸不(上|進|到|飽)"),
    ("cardiorespiratory", "窒息"), ("cardiorespiratory", "上氣不接下氣"), ("cardiorespiratory", "快沒氣"), ("cardiorespiratory", "re:(透|換)不過氣"),
    ("cardiorespiratory", "re:呼吸[^沒不無,]{0,3}(很快|好快|變快|越來越快|很淺|很急|急促|很喘)"), ("cardiorespiratory", "喘得"), ("cardiorespiratory", "re:喘(個)?不停"),
    ("cardiorespiratory", "re:(嘴唇|嘴巴|臉)[^沒不無,]{0,6}(發紫|發青|變紫|變青|紫色|紫紫|黑紫)"),
    ("cardiorespiratory", "re:(血氧|氧氣|spo2)[^沒\\d]{0,8}([5-8]\\d|9[0-3])(?!\\d)"), ("cardiorespiratory", "re:血氧[^沒不無,]{0,4}(很低|過低|偏低|太低|一直掉|往下掉)"),
    # 神經
    ("neuro", "昏過去"), ("neuro", "暈過去"), ("neuro", "暈厥"), ("neuro", "昏厥"), ("neuro", "昏睡"), ("neuro", "re:癲癇(?!藥|病史)"),
    ("neuro", "re:眼前(一黑|發黑|一片黑)"), ("neuro", "re:意識[^沒無,]{0,3}不[太是很]{0,2}(清|好)"),
    ("neuro", "re:叫[^,]{0,6}(沒|沒有|不太|不|都不)[什麼任何會有]{0,3}(反應|回應|理人)"), ("neuro", "re:(嘴巴?|嘴角|臉)[^沒不無,]{0,3}歪"),
    ("neuro", "re:(講|說)話[^沒無,]{0,5}(不清楚|不太清楚|含糊|含含糊糊|大舌頭)"), ("neuro", "口齒不清"), ("neuro", "re:舌頭[^沒不無,]{0,4}打結"), ("neuro", "re:(說|講)出來的話[^,]{0,5}聽不懂"), ("neuro", "re:眼睛?[^沒,]{0,4}(突然)?看不(見|到)"),
    ("neuro", "re:(昏昏睏|一直睡)[^。]{0,12}又[^,]{0,2}(睏|睡)"),
    ("neuro", "re:(左|右|單|半)(手|腳|邊|側)[^沒不無,]{0,7}(沒有?力|無力|不能動|動不了|抬不起來|舉不起來)"),
    ("neuro", "re:不知道(現在|自己|這裡|人)*在(哪|什麼地方)"), ("neuro", "re:倒在[^,]{0,4}(不會動|不動|沒反應)"),
    ("neuro", "手腳無力"), ("neuro", "半邊無力"), ("neuro", "單邊無力"),
    ("neuro", "說話不清楚"), ("neuro", "講話不清楚"), ("neuro", "嘴歪"),
    ("neuro", "突然頭痛"), ("neuro", "劇烈頭痛"), ("neuro", "頭痛欲裂"),
    ("neuro", "暈倒"), ("neuro", "昏倒"), ("neuro", "失去意識"), ("neuro", "叫不醒"),
    ("neuro", "意識不清"), ("neuro", "抽搐"),
    ("neuro", "re:意識[^沒不無清]{0,3}(改變|模糊|混亂|喪失|昏迷|變差|不清)"),
    ("neuro", "re:沒有?意識(?!到|改變|模糊|混亂|不清|障礙|問題)"),
    ("neuro", "re:神[智志][^沒不無清]{0,2}(不清|模糊|混亂|改變)"), ("neuro", "昏迷"),
    ("neuro", "叫不太醒"), ("neuro", "叫不起來"), ("neuro", "叫都叫不醒"),
    ("neuro", "re:叫[^沒不無]{0,3}(都沒|沒有|沒|無)反應"), ("neuro", "迷迷糊糊"), ("neuro", "眼神呆滯"),
    ("neuro", "re:(認不得|不認得|認不出)(人|家人|我|自己|是誰)"),
    ("neuro", "語無倫次"), ("neuro", "胡言亂語"), ("neuro", "答非所問"),
    # 出血（ONC-18：出血持續不止、劇烈頭痛嘔吐 → 立即就醫）
    ("bleeding", "流很多血"), ("bleeding", "大量出血"), ("bleeding", "血流不止"),
    ("bleeding", "流血不止"), ("bleeding", "re:血.{0,4}止不住"), ("bleeding", "吐血"),
    ("bleeding", "咳血"), ("bleeding", "黑便"), ("bleeding", "re:柏油(?!路)"),
    ("bleeding", "re:大便.{0,3}黑"), ("bleeding", "re:便便.{0,3}黑"),
    ("bleeding", "大量血便"), ("bleeding", "一直血便"), ("bleeding", "馬桶都是血"),
    ("bleeding", "re:流血.{0,4}停不(下來|住)"),
    ("bleeding", "re:一直在?(流|出).{0,2}血"), ("bleeding", "re:流血[^沒不無]{0,3}(很多|好多|不停)"),
    ("bleeding", "re:血流(了|得)?(很多|好多|不停)"), ("bleeding", "re:(流|出)了?(好多|很多|一堆)血"),
    ("bleeding", "嘔血"), ("bleeding", "re:(大便|便便|上廁所|排便)[^沒不無]{0,2}都是血"),
    ("bleeding", "re:(吐|咳)[^沒不無抽驗]{0,6}(有|是|出|帶)血(?![壓糖管球小檢氧])"), ("bleeding", "re:(吐|咳)[^沒不無]{0,4}鮮血"),
    ("bleeding", "re:(?<![抽驗輸捐])血[^沒不無]{0,3}(半小時|半個小時|一小時|一個小時|好幾個小時)"), ("bleeding", "血痰"), ("bleeding", "re:痰[^沒不無抽驗]{0,5}血(?![壓糖管球小檢氧])"),
    ("bleeding", "re:咳(嗽|出來|出|到|得)?[的都裡會]?(是|有|帶)?血(?![壓糖管球小檢氧])"),
    # 血止不住的各種說法。「抽血不止一次」「貧血不止是」的「不止」是「不只」，要排除
    ("bleeding", "re:[流出鼻牙齦滲]*血(?![壓糖管球小檢氧紅癌])[^沒不無壓]{0,5}(不止(?![一二兩三四五六七八九十\\d是有])|不停(?![下升變打抽])|停不(下來|住|了)|止不(住|了|下來)|壓不住|(還|都|也|一直)沒(有|辦法)?(停|止住|止血)|沒辦法(停|止住))"),
    ("bleeding", "re:(一直|持續|不停|不斷|還在|還是在?|繼續)(在|的|地)?[^沒不無,抽輸]{0,3}[流出滲冒滴][^沒不無水汗尿淚膿]{0,2}血(?![壓糖管球小檢氧紅癌])"),
    ("bleeding", "re:血(一直|持續|不停|不斷|還在|還是在?)(在|的|地)?[流出滲冒滴]"),
    ("bleeding", "re:止不(住|了|下來)的?[流出滲鼻]{0,2}血(?![壓糖管球小檢氧紅癌])"),
    ("bleeding", "re:[流出鼻滲]血[流滴滲了已經快超過大概約有]{0,6}([一二兩三四五六七八九十\\d]+個?半?多?個?半?小時|半個?多?小時|好幾個?小時|([2-9]\\d|[二三四五六]十)多?分鐘)"),
    # text: 開頭的整句比對（跨逗號）：「流鼻血，壓了很久都停不下來」
    ("bleeding", "text:[流出鼻滲]血[^沒不無咳吐癢淚汗瀉拉。]{0,14}(止不住|停不(下來|住|了)|壓不住|(還|都)沒(有)?(停|止住))"),
    ("bleeding", "re:馬桶[^沒不無,]{0,8}血"), ("bleeding", "re:(吐|嘔)[^沒不無]{0,10}咖啡(渣|色|粉)"), ("bleeding", "大出血"), ("bleeding", "re:(袋子|裡面|嘴巴|滿嘴|衣服|褲子|床單)[^沒不無驗抽檢,]{0,4}(都是|的)鮮?血(?![壓糖管球小紅氧色])"),
    ("bleeding", "re:一?大灘[^,]{0,3}血"), ("bleeding", "re:馬桶[^沒不無,]{0,3}都是紅"), ("bleeding", "re:吐[^沒不無驗抽檢,]{0,10}血(?![壓糖管球小紅氧色])"), ("bleeding", "re:(拉|解|排)出[^沒不無驗抽檢,]{0,8}血(?![壓糖管球小紅氧色])"),
    ("bleeding", "text:(鼻血|流血|出血|滲血)[^。沒停]{0,25}還(是|在)?(一直|繼續|不停)?(流|滲|冒|滿嘴)"), ("bleeding", "血崩"),
    ("bleeding", "re:(大便|屁股|排便|便便|肛門|陰道|下體)[^沒不無驗抽檢,]{0,5}(鮮血|帶血|出血|流血|都是血|一堆血|血塊)"), ("bleeding", "re:(尿|小便)[^沒不無驗抽檢,]{0,5}(都是血|鮮血|血塊)"),
    ("bleeding", "re:黑色的?(大便|便便|稀便|便)"), ("bleeding", "re:血[^沒不無]{0,4}(流到現在|流了?一?(整天|整晚|整夜)|流了?好幾天)"),
    ("bleeding", "re:血[^沒無]{0,8}還在?(一直)?(流|滲|冒)"), ("bleeding", "re:(?<!抽)(?<!抽了)(?<!驗)(好多|很多|一堆|一大堆|滿滿都?是|滿手都?是)血(?![壓糖管球小檢氧紅癌])"),
    ("bleeding", "text:(月經|經血|經期|衛生棉)[^。沒]{0,25}(停不下來|停不了|濕透|血崩|止不住)"), ("bleeding", "re:血塊[^沒不無,]{0,4}(很多|好多|一直)"),
    # 腹瀉：每小時都要拉、拉到有血、連水都喝不下
    ("dehydration", "re:每(個|隔|半|[一二兩三]|十幾?|[二三]十|\\d)*(小時|鐘頭|分鐘)[^沒不無,]{0,6}(拉|瀉|跑一?次?廁所)"), ("bleeding", "re:(拉肚子|腹瀉|拉|瀉)[^沒不無,]{0,5}(有血|帶血|鮮血|都是血)"),
    ("dehydration", "text:造口[^。]{0,30}倒了?(1\\d|[2-9]\\d|[二三四]?十[一二三四五六七八九幾]?)多?次"),      # 造口病人用倒袋次數；10 次以上，門檻待臨床確認
    ("dehydration", "re:水[^沒,]{0,3}(喝|吞)不(下|進)"),
    # 脫水／無法進食飲水
    ("dehydration", "沒有尿"), ("dehydration", "沒尿"), ("dehydration", "尿不出來"),
    ("dehydration", "喝不下水"), ("dehydration", "喝水都吐"), ("dehydration", "吃什麼都吐"),
    ("dehydration", "水瀉不止"), ("dehydration", "站起來就暈"),
    ("dehydration", "re:暈.{0,4}站不(起來|穩)"),
    # 過敏反應
    ("allergy", "全身起疹子"), ("allergy", "全身起紅疹"), ("allergy", "全身蕁麻疹"),
    ("allergy", "re:(臉|嘴唇|舌頭|喉嚨|眼皮).{0,3}腫"), ("allergy", "re:喉嚨.{0,2}緊(?!張)"),
    ("allergy", "口水吞不下"),
    ("allergy", "口水都吞不下"),
    # 外傷
    ("injury", "骨折"), ("injury", "撞到頭"), ("injury", "頭撞到"),
    ("injury", "re:跌倒.{0,4}頭"),
    # 止痛藥過量
    ("medication", "re:(止痛藥|嗎啡)[^沒不無會]{0,4}(過量|太多|超量)"),
    ("medication", "re:(吃|用|打|貼)了?(太多|過量)[^沒不無會]{0,3}(止痛|嗎啡)"),
]

MEDIUM: list[tuple[str, str]] = [
    ("symptom", "很痛"), ("symptom", "痛很久"), ("symptom", "吐很多次"), ("symptom", "一直吐"),
    ("symptom", "一直拉肚子"), ("symptom", "頭暈"), ("symptom", "會喘"), ("symptom", "re:就(很|好|開始)?喘"), ("symptom", "有點喘"),
    ("neuro", "嗜睡"), ("neuro", "昏昏沉沉"), ("neuro", "re:(講|說)話[^沒不無]{0,2}怪怪"),
    ("medication", "藥吃錯了"), ("medication", "忘記吃藥"),
    ("vital", "血糖很高"), ("vital", "血壓很高"),
    ("infection", "傷口紅腫"), ("infection", "re:人工血管.{0,6}(紅|腫|痛|流膿|滲)"),
    ("bleeding", "尿尿有血"), ("bleeding", "尿血"), ("bleeding", "血尿"), ("bleeding", "血便"),
    ("bleeding", "流鼻血"), ("bleeding", "牙齦流血"), ("bleeding", "瘀青"),
    ("bleeding", "re:(牙齦|牙肉|鼻子?|嘴巴|口腔|傷口|皮膚|皮下|針孔|輕度|輕微|有點)[^沒不無,]{0,4}(出血|流血|滲血)"), ("bleeding", "出血點"), ("bleeding", "紫斑"), ("bleeding", "re:(尿|小便)[^沒不無,]{0,5}(紅色|紅紅|粉紅)"),
    ("symptom", "re:拉[^沒不無,]{0,4}(個不停|停不下來|不停)"), ("neuro", "恍神"), ("cardiorespiratory", "re:(心臟|胸口|胸部)[^沒無,]{0,4}不舒服"),
    ("injury", "跌倒"),
    ("swallowing", "吞不下"),
]

# 一天拉肚子 7 次以上（CTCAE grade 3；同意書列為緊急）：不必等症狀評估問完。單一樣式寫不下，另外用 _stool_screen
STOOL = {
    "subject": r"拉肚子|腹瀉|水瀉|拉稀|水便|稀便|大便|大號|落屎|排便|跑廁所|上廁所|瀉(?!藥|劑)|拉(?![筋伸單力鏈環背傷鍊繩我著起開住不])",
    "count": r"(?<![\d.])(?:\d{1,2}(?:[、,~\-到至或]|多?到))?(?:[7-9]|[1-9]\d{1,2})(?!\d)[多幾]?[次回趟遍擺](?!化療|療程|治療|打|針|回診|複診|住院|來|抽)"
             r"|(?:[一二三四五六]?十[一二三四五六七八九]?|[六七八九]?[七八九])[多幾]?[次回趟遍擺](?!化療|療程|治療|打|針|回診|複診|住院|來|抽)",
    "before": r"第?(?:%s)了?(?:的|都是)?(?:拉肚子|腹瀉|水便|稀便|水瀉|廁所|跑廁所|大便|大號)",       # 「跑了十次廁所，都是水」
    "gap": 20,
    "watery": r"拉|瀉|稀|水便|大便|大號|是水|像水|水水",       # 只說廁所時，要有這些字才算腹瀉（可能是排尿）
    "other": r"(藥|餐|喝水|水分|漱口|化療(?!後)|打針|尿|咳|走|跑步)[^沒還,]{0,8}$",          # 次數在講別的事
    "course": r"化療|療程|治療|打針",                           # 「化療第 8 次拉肚子」的次數是療程，不是腹瀉
    "under": r"(沒有|沒|不到|沒到|未達|不超過|不會超過|少於)$",
    "span": r"個月|這個?月|禮拜|星期|[一每這上下整兩幾][週周]",
    "daily": r"每天|一天|天天|每日|今天|今日|昨天|昨晚|到現在|小時",
    "past": r"上次|上回|之前|以前|上個月|去年|上[週周]|上個?禮拜|上個?星期|那時",
    "now": r"今天|今日|昨天|昨晚|到現在|現在已",
    "exercise": r"拉鍊|拉鏈|彈力帶|手臂|往上|往下|筋|復健|伸展|運動|單槓|瑜珈|肌力|訓練",
}
STOOL["before"] = STOOL["before"] % STOOL["count"]

# 否定詞（必須緊貼關鍵字，中間只允許填充字）
_NEG_CUES = ["沒有", "並沒有", "沒", "無", "不會", "不再", "未曾", "從未", "並未", "未", "不"]
_FILLERS = ["什麼", "怎麼", "有", "再", "很", "太", "在", "到", "超過", "那麼", "那", "會", "持續"]
# 假設／預防語境（同一子句、關鍵字之前任意位置）
_HYPOTHETICAL = ["如果", "假如", "萬一", "要是", "假設", "會不會", "是否會", "預防", "避免",
                 "擔心會", "怕會", "以免", "怎樣算", "什麼情況"]
_NOT_HYPOTHETICAL = (r"預防(針|性|藥|接種|注射)|(預防|避免|以免)[^,]{0,12}(還是|還在|已經|後來|現在|今天|剛剛|剛才)"
                     r"|(如果|要是)[^,]{0,6}(走|爬|躺|站|坐|動|咳|吸氣|運動)[^,]{0,4}就")
# 子句切分：標點與轉折詞。不用「不過」：會把「喘不過氣」切斷（轉折的「不過」多半已在標點後）
_CLAUSE_SPLIT = re.compile(r"[,，。!！?？;；、\n~～]|(?<!\d)\.|\.(?!\d)|(?=但是|可是|只是|然後|結果)|(?<!不)(?=但)")
_SENTENCE_SPLIT = re.compile(r"[。!！?？;；\n]")
# 體溫：環境溫度語境不算
_AMBIENT = ["天氣", "氣溫", "外面", "室溫", "水溫", "洗澡", "熱水", "溫度計壞"]
_BODY = ["體溫", "耳溫", "額溫", "腋溫", "口溫", "發燒", "燒到"]        # 有這些字就是在講體溫（「洗完澡量體溫39度」）
_TEMP_RE = re.compile(r"(\d{2}(?:\.\d+)?)\s*(?:度|°|℃|c(?![a-z]))")
_TEMP_CTX_RE = re.compile(r"(?:(?:體溫計|溫度計|耳溫槍|額溫槍)[^\d]{0,6}|(?:體溫|溫度|耳溫|額溫|口溫|腋溫|量|燒到|發燒)[^\d]{0,3})(\d{2}(?:\.\d+)?)")
# 只說數字（「三次都是38.4」）：38.0–42.9 又帶小數，且同一句沒有在講體重或檢驗值，就當成體溫
_BARE_TEMP_RE = re.compile(r"(?<![\d.])((?:3[89]|4[0-2])\.\d)(?![\d%]|kg|公|cm|g|元|萬|千|分)")
_NOT_TEMP = ["體重", "重量", "血小板", "白血球", "血球", "血色素", "指數", "數值", "蛋白", "報告", "身高", "腰圍", "瘦", "胖"]
_ZH_TEMP_RE = re.compile(r"(四十[一二]?|三十?[七八九](?=度|半|點)|三十[七八九])度?(半|點五|五)?")
_ZH_NUM = {"三七": 37, "三八": 38, "三九": 39, "三十七": 37, "三十八": 38, "三十九": 39, "四十": 40, "四十一": 41, "四十二": 42}

_SEVERITY_ORDER = {"none": 0, "medium": 1, "high": 2}


@dataclass(frozen=True)
class RedFlagProfile:
    """科別的紅旗設定（來自 knowledge/<科別>/manifest.json 的 redflag 區塊）。

    fever_level  發燒詞的嚴重度：high | medium
    temp_high    體溫 ≥ 此值判 HIGH；None = 體溫不會單獨判 HIGH
    temp_medium  體溫 ≥ 此值判 MEDIUM；None = 不判
    extra_high / extra_medium  科別專屬規則，格式同 HIGH_PHYSICAL：[[類別, 關鍵字或 re:樣式], …]
    """
    fever_level: str = "medium"
    temp_high: float | None = None
    temp_medium: float | None = 38.0
    extra_high: tuple = ()
    extra_medium: tuple = ()

    @classmethod
    def from_dict(cls, d: dict | None) -> "RedFlagProfile":
        d = d or {}
        level = d.get("fever_level", "medium")
        if level not in ("high", "medium"):
            raise ValueError(f"redflag.fever_level 只能是 high 或 medium：{level}")
        return cls(fever_level=level, temp_high=d.get("temp_high"), temp_medium=d.get("temp_medium", 38.0),
                   extra_high=tuple(tuple(r) for r in d.get("extra_high", [])),
                   extra_medium=tuple(tuple(r) for r in d.get("extra_medium", [])))

    def rules(self) -> tuple[list, list]:
        """合併後的 (HIGH 規則, MEDIUM 規則)：通用核心＋發燒詞（依等級）＋科別擴充。"""
        high = list(HIGH_PHYSICAL) + [tuple(r) for r in self.extra_high]
        medium = list(MEDIUM) + [tuple(r) for r in self.extra_medium]
        (high if self.fever_level == "high" else medium)[:0] = FEVER_TERMS
        return high, medium


# 通用預設（未指定科別、也讀不到科別設定時）：發燒為 MEDIUM，體溫 ≥38 為 MEDIUM
CORE_PROFILE = RedFlagProfile()


def profile_for(dept_id: str | None = None) -> RedFlagProfile:
    """依科別取得紅旗設定；未指定時用預設科別。"""
    import departments
    return RedFlagProfile.from_dict(departments.get(dept_id).redflag)


@dataclass
class RedFlagResult:
    is_emergency: bool
    severity: str                       # "none" | "medium" | "high"
    matched_keywords: list[str] = field(default_factory=list)
    via: str = "keyword"                # "keyword" | "vector" | "none"
    category: str = "none"              # fever | cardiorespiratory | ... | self_harm | none

    # 與舊 AlertResult 相容
    @property
    def is_high(self) -> bool:
        return self.severity == "high"


# ── 工具 ──────────────────────────────────────────────────────────
def normalize(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).lower()


def clauses(text: str) -> list[str]:
    return [c for c in _CLAUSE_SPLIT.split(text) if c]


def _find(clause: str, pattern: str) -> list[int]:
    """回傳 pattern 在子句中每次出現的起始位置。"""
    if pattern.startswith("re:"):
        return [m.start() for m in re.finditer(pattern[3:], clause)]
    out, i = [], clause.find(pattern)
    while i != -1:
        out.append(i)
        i = clause.find(pattern, i + 1)
    return out


def _sentences(norm: str) -> list[str]:
    return [s for s in _SENTENCE_SPLIT.split(norm) if s]


def _clause_start(sentence: str, pos: int) -> int:
    return sentence.rfind(",", 0, pos) + 1


def _match_text_rules(sentences: list[str], rules: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """「text:」規則：跨逗號比對整句；否定與假設只看開頭所在的子句。"""
    return [(cat, m.group(0)) for cat, pat in rules if pat.startswith("text:")
            for s in sentences for m in re.finditer(pat[5:], s)
            if not _suppressed(s[_clause_start(s, m.start()):], m.start() - _clause_start(s, m.start()))]


def _stool_screen(sentences: list[str]) -> str | None:
    """一天腹瀉達 7 次：回傳要顯示的字（以「次」等單位結尾），沒有就 None。"""
    R = STOOL
    for s in sentences:
        watery, exercise, count = re.search(R["watery"], s), re.search(R["exercise"], s), re.compile(R["count"])
        for m in re.finditer(R["before"], s):
            prefix = s[_clause_start(s, m.start()):m.start()]
            nth = m.group(0).startswith("第") and (re.search(R["course"], prefix) or not re.search(R["now"] + "|已經|了", s))
            if watery and not nth and not _stool_excluded(prefix, "", m.group(0), s):
                return re.search(R["count"], m.group(0)).group(0)
        for m in re.finditer(R["subject"], s):
            word, prefix = m.group(0), s[_clause_start(s, m.start()):m.start()]
            if ("廁所" in word and not watery) or (word == "拉" and exercise):
                continue
            for c in count.finditer(s, m.end(), m.end() + R["gap"] + 12):      # 只看附近：訊息很長也不會變慢
                gap = s[m.end():c.start()]
                if len(gap) > R["gap"]:
                    break
                if not _stool_excluded(prefix, gap, word, s):
                    return f"{word}{gap if len(gap) < 7 else '…'}{c.group(0)}"
    return None


def _stool_excluded(prefix: str, gap: str, word: str, sentence: str) -> bool:
    R, near = STOOL, prefix + gap
    return (_hypothetical(near) or _immediately_negated(prefix)
            or bool(re.search(R["under"], gap) or re.search(R["other"], gap))
            or bool(re.search(R["span"], near) and not re.search(R["daily"], near))
            or bool(re.search(R["past"], near) and not re.search(R["now"], near)))


def _label(pattern: str, clause: str, pos: int) -> str:
    if pattern.startswith("re:"):
        return re.compile(pattern[3:]).match(clause, pos).group(0)
    return pattern


def _immediately_negated(prefix: str) -> bool:
    """prefix 是關鍵字前方（同子句）的文字。去掉尾端填充字後，是否以否定詞結尾。"""
    p = prefix
    changed = True
    while changed and p:
        changed = False
        for f in _FILLERS:
            if p.endswith(f):
                p = p[: -len(f)]
                changed = True
    return any(p.endswith(n) for n in _NEG_CUES)


def _hypothetical(prefix: str) -> bool:
    """關鍵字前面有假設或預防用語。「打了預防針之後發燒」「如果走路就會胸痛」是正在發生的事，不算。"""
    p = re.sub(_NOT_HYPOTHETICAL, "", prefix)
    return any(h in p for h in _HYPOTHETICAL)


def _suppressed(clause: str, pos: int) -> bool:
    prefix = clause[:pos]
    if _hypothetical(prefix):
        return True
    return _immediately_negated(prefix)


def _match_rules(clause_list: list[str], rules: list[tuple[str, str]]) -> list[tuple[str, str]]:
    hits = []
    for cat, pat in rules:
        if pat.startswith("text:"):
            continue
        for cl in clause_list:
            hit = next((p for p in _find(cl, pat) if not _suppressed(cl, p)), None)
            if hit is not None:
                hits.append((cat, _label(pat, cl, hit)))
                break
    return hits


def parse_temperature(clause: str) -> float | None:
    """抓子句中的體溫數值（35–43°C）；環境溫度語境回傳 None。"""
    if any(a in clause for a in _AMBIENT) and not any(b in clause for b in _BODY):
        return None
    vals = [float(m.group(1)) for m in _TEMP_RE.finditer(clause)]
    vals += [float(m.group(1)) for m in _TEMP_CTX_RE.finditer(clause)]
    if any(k in clause for k in ("度", "燒", "溫")):
        vals += [_ZH_NUM[m.group(1)] + (0.5 if m.group(2) else 0) for m in _ZH_TEMP_RE.finditer(clause)]
    if not any(w in clause for w in _NOT_TEMP):
        vals += [float(m.group(1)) for m in _BARE_TEMP_RE.finditer(clause)]
    vals = [v for v in vals if 35.0 <= v <= 43.0]
    return max(vals) if vals else None


def _temperature_screen(clause_list: list[str], profile: RedFlagProfile) -> tuple[str, str] | None:
    best = None
    for cl in clause_list:
        t = parse_temperature(cl)
        if t is None:
            continue
        # 「沒有到 38 度」「不到38度」視為否定
        m = re.search(r"\d|三十|四十|三[七八九]", cl)
        if m and _immediately_negated(cl[: m.start()]):
            continue
        at = m.start() if m else len(cl)
        if _hypothetical(cl[:at]) or any(h in cl[at:] for h in _HYPOTHETICAL if h not in ("預防", "避免", "以免")):
            continue
        if best is None or t > best:
            best = t
    if best is None:
        return None
    if profile.temp_high is not None and best >= profile.temp_high:
        return ("high", f"體溫{best:g}°C")
    if profile.temp_medium is not None and best >= profile.temp_medium:
        return ("medium", f"體溫{best:g}°C")
    return None


# ── 關鍵字層 ──────────────────────────────────────────────────────
def _keyword_screen(text: str, profile: RedFlagProfile | None = None) -> RedFlagResult:
    profile = profile or profile_for()
    high_rules, medium_rules = profile.rules()
    norm = normalize(text)
    cl = clauses(norm)

    # 自傷：整句比對，不套否定／假設
    self_harm = [m.group(0) for kw in HIGH_SELF_HARM
                 for m in [re.search(kw[3:] if kw.startswith("re:") else re.escape(kw), norm)] if m]
    self_harm = list(dict.fromkeys(self_harm))
    if self_harm:
        return RedFlagResult(True, "high", self_harm, "keyword", "self_harm")

    temp = _temperature_screen(cl, profile)
    sentences = _sentences(norm)
    high = _match_rules(cl, high_rules) + _match_text_rules(sentences, high_rules)
    stool = _stool_screen(sentences)
    if stool:
        high.append(("dehydration", stool))
    if temp and temp[0] == "high":
        high.insert(0, ("fever", temp[1]))
    if high:
        terms = list(dict.fromkeys(t for _, t in high))
        return RedFlagResult(True, "high", terms, "keyword", high[0][0])

    med = _match_rules(cl, medium_rules)
    if temp and temp[0] == "medium":
        med.insert(0, ("fever", temp[1]))
    if med:
        terms = list(dict.fromkeys(t for _, t in med))
        return RedFlagResult(True, "medium", terms, "keyword", med[0][0])

    return RedFlagResult(False, "none", [], "none", "none")


# ── 向量補充（惰性載入，失敗則優雅降級）──────────────────────────
_VECTOR_EXEMPLARS = {
    "high": [
        "我覺得我快不行了", "喘不上來很難受", "整個人快昏過去",
        "我真的撐不住了想結束這一切", "活著好痛苦不想再撐了",
        "燒得很厲害退不下來", "全身發冷一直發抖", "大便黑黑的像柏油一樣", "一直流血止不住",
    ],
    "medium": [
        "吐到整個人虛脫", "肚子絞痛拉個不停",
    ],
}
# cosine 相似度門檻（paraphrase-multilingual-MiniLM-L12-v2，見 embedding.REDFLAG_MODEL）。MiniLM 對中文短句普遍給出高相似度：0.72 時「我手腳麻麻的」「一直想吐」
# 「嘴巴破了好痛」都會被升級（20 句常見症狀描述有 6 句誤報）；0.85 時為 0。
# 原本只靠向量才抓到的急症說法（流血停不下來、冒冷汗）已改由關鍵字負責。見 test_redflag.py 的向量檢查。
_VECTOR_THRESHOLD = 0.85

_embedder = None
_exemplar_vecs = None


def _load_vectors():
    global _embedder, _exemplar_vecs
    if _embedder is not None:
        return
    try:
        import numpy as np
        from embedding import REDFLAG_MODEL, make_embedding_function
        # 固定用門檻校準時的模型，不跟著檢索模型（EMBED_MODEL）換
        ef = make_embedding_function(REDFLAG_MODEL)
        vecs = {}
        for level, phrases in _VECTOR_EXEMPLARS.items():
            arr = np.array(ef(phrases), dtype=np.float32)
            arr = arr / (np.linalg.norm(arr, axis=1, keepdims=True) + 1e-9)
            vecs[level] = arr
        _embedder = ef
        _exemplar_vecs = vecs
        globals()["_np"] = np
    except Exception as e:
        print(f"[redflag] 向量補充停用（關鍵字底線仍運作）：{type(e).__name__}: {str(e)[:80]}")
        _embedder = False   # 標記為載入失敗，不再重試


def _vector_screen(text: str) -> RedFlagResult | None:
    _load_vectors()
    if not _embedder:
        return None
    np = globals()["_np"]
    q = np.array(_embedder([text]), dtype=np.float32)[0]
    q = q / (np.linalg.norm(q) + 1e-9)
    for level in ("high", "medium"):
        sims = _exemplar_vecs[level] @ q
        if float(sims.max()) >= _VECTOR_THRESHOLD:
            return RedFlagResult(True, level, [], "vector", "vector")
    return None


# ── 主入口 ────────────────────────────────────────────────────────
def screen(text: str, use_vector: bool = True, dept: str | None = None) -> RedFlagResult:
    """關鍵字為底；未命中 HIGH 且啟用向量時，用向量補一層。取較嚴重者。
    dept：病患所屬科別（決定發燒等級、體溫門檻與科別擴充規則）；未指定用預設科別。"""
    kw = _keyword_screen(text, profile_for(dept))
    if kw.severity == "high" or not use_vector:
        return kw
    vec = _vector_screen(text)
    if vec is None:
        return kw
    return vec if _SEVERITY_ORDER[vec.severity] > _SEVERITY_ORDER[kw.severity] else kw


# 與舊 API 相容的別名
def detect_emergency(text: str) -> RedFlagResult:
    return screen(text)
