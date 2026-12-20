"""Letter-language detection: English vs Simplified vs Traditional Chinese.

The reply pipeline answers in the language of the incoming letter
(English -> English, Simplified -> Simplified, Traditional ->
Traditional). Detection is deliberately simple and dependency-free:
count CJK characters vs Latin letters, then look for characters that
only exist in Traditional Chinese. Mixed letters follow the dominant
script; a short English letter quoting a Chinese name still counts as
English, and a Chinese letter with a few English words stays Chinese.
"""

# High-frequency Traditional-only characters; membership only.
_TRAD_COMMON = set("這裡們麼為國時會說來過還進遠運邊達選適長門問開關聞聲聽讀寫畫書買賣貴賽贏辦務動勞醫藥廠廣應當錄彎強張後從復德心態懷戰戲戶擔據擾擴數斷晉晝曉曆書東條楊楓業極榮構槍標樣樸樹橋機橫檔檢櫃櫥櫻欄權歡歐歲歷歸殘殼毀氣漢湯溝滿漁漂漆漿潰澤濕濟濤濱灣灑灘災烏無煙煩愛爺牆牽犧狀狹獨獲獵獸獻環現產畝疊痙瘋療發盜盡監盤盧盪真眾睜瞞瞭礎礙禮禍禪種稱穀積穎穩窮竄竊競筆節範築篩簡簽籌籃籤糧糾紀紅紋納紐純紗紙級紛紡細終組結絕絞絡給絨統絲綁綢綿緊緒線緯練經綜綠維綱網緩緝編緣縣縫總績繞繪繩繫繭繳繼續纏纖罷羅習翹聖聯聰聳肅腸膚膠膩膽臉臍臘臨臺與興舊舖艙艦艱藝莖萊萬葉著葦蒼蓋蓮蔣蔥蔭蕭蕩薑薩藍藥蘆蘇蘭蘿處虛號虧蛻蝕蝦蟬蠅蠍蠟蠶蠻術衛衝補裝裡製複褲襯襲覆見規視親覺覽觀觸訂計訊討訓託記訟訣訪設許訴診註證評詞詠試詩話該詳誇誌認語誠誤說誰課誼調談請諒論諜諮諱諾謀謁謂謄謊謎謙講謝謠謬謹譏識譚譜警譯議護譽讀變讓讚谷豎豐豔豬貓貝貞負財貢貧貨販貪貫責貯貴貶買貸費貼貿賀賂賃賄資賈賊賑賓賜賞賠賢賣賤賦質賬賭賴購賽賺贈贊贋贍贏贖贗贛車軋軌軍軒")

EN = "en"
ZH_HANS = "zh-Hans"
ZH_HANT = "zh-Hant"


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def detect_language(text: str | None) -> str:
    """Return 'en', 'zh-Hans' or 'zh-Hant' for a letter's text.

    Empty / symbol-only text defaults to Simplified Chinese (the
    historical default of this product).
    """
    if not text:
        return ZH_HANS
    cjk = sum(1 for ch in text if _is_cjk(ch))
    latin = sum(1 for ch in text if ch.isascii() and ch.isalpha())
    if cjk == 0:
        return EN if latin else ZH_HANS
    # ~5 Latin letters make a word; one CJK char carries roughly a
    # word's worth of meaning. English wins only when clearly dominant.
    if latin > 0 and latin / 5.0 > cjk * 1.5:
        return EN
    trad = sum(1 for ch in text if ch in _TRAD_COMMON)
    if trad >= 2 or (trad >= 1 and trad / cjk >= 0.05):
        return ZH_HANT
    return ZH_HANS


def is_english(language: str | None) -> bool:
    return language == EN


def language_name(language: str) -> str:
    return {EN: "English", ZH_HANS: "简体中文", ZH_HANT: "繁體中文"}.get(
        language, "简体中文")
