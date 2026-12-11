"""
把 GPS 坐标翻成地名（离线），结果写进 geo 表。

为什么离线
----------
高德/百度/Nominatim 这类在线接口都要 key，而且 Nominatim 限 1 请求/秒，
2.5 万个坐标点要跑 7 小时，还得联网。这里用 GeoNames 的 cities1000
（全球 4 万人口以上城镇，约 12 万条）做最近邻查找，纯本地、
2.5 万个点几秒跑完。代价是**精度只到城市级**（约 10 公里），
能回答"这张在海边还是山里、在厦门还是泉州"，
但回答不了"在环岛路的哪一段"。日常选片够用。

坐标先按 0.01 度（约 1.1 km）聚桶再查，这样同一个景区只查一次。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"

# 经纬度聚桶精度：小数点后 2 位 ≈ 1.1 km
DD = 2

# 直辖市：GeoNames 把城区拆成一个个街道（海淀、望京、回龙观、北七家……），
# 照原样出标签会让筛选栏塞满一百多个"北京街道"。所以直辖市一律只留市名。
MUNICIPALITY = {
    "Beijing": "北京", "Tianjin": "天津", "Shanghai": "上海", "Chongqing": "重庆",
    "Hong Kong": "中国香港", "Macau": "中国澳门",
}

# 省级行政区 GeoNames 拼音 -> 中文
PROV = {
    "Beijing": "北京", "Tianjin": "天津", "Hebei": "河北", "Shanxi": "山西",
    "Nei Mongol": "内蒙古", "Inner Mongolia": "内蒙古", "Liaoning": "辽宁", "Jilin": "吉林",
    "Heilongjiang": "黑龙江", "Shanghai": "上海", "Jiangsu": "江苏",
    "Zhejiang": "浙江", "Anhui": "安徽", "Fujian": "福建", "Jiangxi": "江西",
    "Shandong": "山东", "Henan": "河南", "Hubei": "湖北", "Hunan": "湖南",
    "Guangdong": "广东", "Guangxi": "广西", "Hainan": "海南", "Chongqing": "重庆",
    "Sichuan": "四川", "Guizhou": "贵州", "Yunnan": "云南", "Xizang": "西藏",
    "Shaanxi": "陕西", "Gansu": "甘肃", "Qinghai": "青海", "Ningxia": "宁夏",
    "Xinjiang": "新疆", "Taiwan": "台湾", "Hong Kong": "香港", "Macau": "澳门",
}

# 城市拼音 -> 中文。只列实际会用到的，查不到就回退拼音（能认，只是不好看）
CITY = {
    "Beijing": "北京", "Shanghai": "上海", "Tianjin": "天津", "Chongqing": "重庆",
    "Guangzhou": "广州", "Shenzhen": "深圳", "Dongguan": "东莞", "Foshan": "佛山",
    "Zhuhai": "珠海", "Zhongshan": "中山", "Huizhou": "惠州", "Shantou": "汕头",
    "Xiamen": "厦门", "Fuzhou": "福州", "Quanzhou": "泉州", "Zhangzhou": "漳州",
    "Putian": "莆田", "Longyan": "龙岩", "Sanming": "三明", "Nanping": "南平",
    "Ningde": "宁德", "Hangzhou": "杭州", "Ningbo": "宁波", "Wenzhou": "温州",
    "Jiaxing": "嘉兴", "Huzhou": "湖州", "Shaoxing": "绍兴", "Jinhua": "金华",
    "Taizhou": "台州", "Zhoushan": "舟山", "Lishui": "丽水", "Quzhou": "衢州",
    "Nanjing": "南京", "Suzhou": "苏州", "Wuxi": "无锡", "Changzhou": "常州",
    "Nantong": "南通", "Yangzhou": "扬州", "Zhenjiang": "镇江", "Xuzhou": "徐州",
    "Hefei": "合肥", "Wuhu": "芜湖", "Bengbu": "蚌埠", "Huangshan": "黄山",
    "Jinan": "济南", "Qingdao": "青岛", "Yantai": "烟台", "Weihai": "威海",
    "Weifang": "潍坊", "Zibo": "淄博", "Taian": "泰安", "QuFu": "曲阜",
    "Zhengzhou": "郑州", "Luoyang": "洛阳", "Kaifeng": "开封", "Anyang": "安阳",
    "Wuhan": "武汉", "Yichang": "宜昌", "Xiangyang": "襄阳", "Jingzhou": "荆州",
    "Changsha": "长沙", "Zhangjiajie": "张家界", "Hengyang": "衡阳",
    "Nanchang": "南昌", "Ganzhou": "赣州", "Jingdezhen": "景德镇", "Jiujiang": "九江",
    "Chengdu": "成都", "Mianyang": "绵阳", "Leshan": "乐山", "Kangding": "康定",
    "Jiuzhaigou": "九寨沟", "Emeishan": "峨眉山",
    "Kunming": "昆明", "Dali": "大理", "Lijiang": "丽江", "Xishuangbanna": "西双版纳",
    "Shangri-La": "香格里拉", "Jinghong": "景洪", "Tengchong": "腾冲",
    "Guiyang": "贵阳", "Zunyang": "遵义", "Zunyi": "遵义", "Anshun": "安顺",
    "Kaili": "凯里", "Libobo": "荔波", "Libo": "荔波",
    "Nanning": "南宁", "Guilin": "桂林", "Yangshuo": "阳朔", "Liuzhou": "柳州",
    "Beihai": "北海", "Wuzhou": "梧州",
    "Haikou": "海口", "Sanya": "三亚", "Qionghai": "琼海", "Wanning": "万宁",
    "Xi'an": "西安", "Xian": "西安", "Xianyang": "咸阳", "Baoji": "宝鸡",
    "Lanzhou": "兰州", "Dunhuang": "敦煌", "Zhangye": "张掖", "Jiayuguan": "嘉峪关",
    "Xining": "西宁", "Yinchuan": "银川", "Urumqi": "乌鲁木齐", "Kashgar": "喀什",
    "Lhasa": "拉萨", "Shigatse": "日喀则", "Nyingchi": "林芝",
    "Shenyang": "沈阳", "Dalian": "大连", "Anshan": "鞍山", "Dandong": "丹东",
    "Changchun": "长春", "Jilin": "吉林", "Yanji": "延吉",
    "Harbin": "哈尔滨", "Qiqihar": "齐齐哈尔", "Mudanjiang": "牡丹江",
    "Hohhot": "呼和浩特", "Baotou": "包头", "Ordos": "鄂尔多斯",
    "Shijiazhuang": "石家庄", "Tangshan": "唐山", "Qinhuangdao": "秦皇岛",
    "Baoding": "保定", "Chengde": "承德", "Zhangjiakou": "张家口",
    "Taiyuan": "太原", "Datong": "大同", "Pingyao": "平遥", "Wutaishan": "五台山",
    "Huangshan Shi": "黄山", "Guilin Shi": "桂林",
    # 常见境外/港澳台
    "Hong Kong": "香港", "Macau": "澳门", "Taipei": "台北", "Kaohsiung": "高雄",
    "Taichung": "台中", "Tokyo": "东京", "Osaka": "大阪", "Kyoto": "京都",
    "Seoul": "首尔", "Bangkok": "曼谷", "Chiang Mai": "清迈", "Phuket": "普吉",
    "Singapore": "新加坡", "Kuala Lumpur": "吉隆坡", "Bali": "巴厘岛",
    "Manila": "马尼拉", "Hanoi": "河内", "Ho Chi Minh City": "胡志明市",
    "Paris": "巴黎", "London": "伦敦", "Rome": "罗马", "Milan": "米兰",
    "Venice": "威尼斯", "Barcelona": "巴塞罗那", "Madrid": "马德里",
    "Berlin": "柏林", "Munich": "慕尼黑", "Amsterdam": "阿姆斯特丹",
    "Zurich": "苏黎世", "Interlaken": "因特拉肯", "Vienna": "维也纳",
    "Prague": "布拉格", "Istanbul": "伊斯坦布尔", "Dubai": "迪拜",
    "New York City": "纽约", "New York": "纽约", "Los Angeles": "洛杉矶",
    "San Francisco": "旧金山", "Seattle": "西雅图", "Chicago": "芝加哥",
    "Boston": "波士顿", "Washington": "华盛顿", "Las Vegas": "拉斯维加斯",
    "Honolulu": "檀香山", "Vancouver": "温哥华", "Toronto": "多伦多",
    "Sydney": "悉尼", "Melbourne": "墨尔本", "Auckland": "奥克兰",
    "Cairo": "开罗", "Cape Town": "开普敦", "Nairobi": "内罗毕",
    # —— 以下是本库实际出现过的县/镇级地名（GeoNames 把乡镇也收了），
    #    不补的话筛选栏里会是一堆拼音，用户根本没法认。
    "Yongqing": "永清", "Rizhao": "日照", "Tangkou": "汤口", "Dalian": "大连",
    "Baotou": "包头", "Beidao": "北道", "Guilin": "桂林", "Hohhot": "呼和浩特",
    "Lushun": "旅顺", "Xinghe": "兴和", "Guzhen": "固镇", "Shijiazhuang": "石家庄",
    "Yangshuo": "阳朔", "Datong": "大同", "Haoxinying": "毫沁营", "Renqiu": "任丘",
    "Tiandu": "天涯", "Bashan": "巴山", "Beihai": "北海", "Botou": "泊头",
    "Changli": "昌黎", "Longjiang": "龙江", "Majunying": "马军营",
    "Xiaozhan": "小站", "Yingcun": "英村", "Zhuozishan": "卓资山",
    "Beidaihe": "北戴河", "Caigongzhuang": "蔡公庄", "Dawa": "大洼",
    "Fenghuang": "凤凰", "Gulou": "鼓楼", "Handan": "邯郸", "Jining": "集宁",
    "Lixian": "蠡县", "Longshan": "龙山", "Luancheng": "栾城", "Qinhong": "秦虹",
    "Shengli": "胜利", "Shengrenjian": "圣人涧", "Shicheng": "石城",
    "Suzhou": "苏州", "Tai'an": "泰安", "Tangzang": "唐藏", "Wanghailou": "望海楼",
    "Wulaocun": "五老村", "Xibali": "西八里", "Xinchengzi": "新城子",
    "Xincun": "新村", "Xingtai": "邢台", "Xiong'erzhai": "熊儿寨",
    "Xufang": "许坊", "Yanta": "雁塔", "Yaoliuqiao": "杨柳青", "Yima": "义马",
    "Zhanggang": "漳港", "Antai": "安泰", "Baoding": "保定", "Yuanwu": "原武",
    "Xihu": "西湖", "Lehua": "乐化", "Jinpen": "金盆", "Guwei": "古魏",
    "Gegu": "葛沽", "Changping": "昌平", "Fengtai": "丰台", "Lugu": "鲁谷",
}

# 同名城市按省区分（Suzhou 江苏=苏州、安徽=宿州；这两个不能混）
CITY_BY_PROV = {
    ("Anhui", "Suzhou"): "宿州",
    ("Jiangsu", "Suzhou"): "苏州",
    ("Inner Mongolia", "Jining"): "集宁",
    ("Shandong", "Jining"): "济宁",
}

# 国家代码 -> 中文（只列常用的，其余保留代码）
CC = {
    "CN": "中国", "HK": "中国香港", "MO": "中国澳门", "TW": "中国台湾",
    "JP": "日本", "KR": "韩国", "TH": "泰国", "SG": "新加坡", "MY": "马来西亚",
    "ID": "印度尼西亚", "PH": "菲律宾", "VN": "越南", "KH": "柬埔寨",
    "US": "美国", "CA": "加拿大", "GB": "英国", "FR": "法国", "DE": "德国",
    "IT": "意大利", "ES": "西班牙", "NL": "荷兰", "CH": "瑞士", "AT": "奥地利",
    "CZ": "捷克", "TR": "土耳其", "AE": "阿联酋", "AU": "澳大利亚",
    "NZ": "新西兰", "EG": "埃及", "ZA": "南非", "KE": "肯尼亚", "RU": "俄罗斯",
    "IN": "印度", "MN": "蒙古", "KZ": "哈萨克斯坦", "NP": "尼泊尔",
}


def cn_name(pinyin: str | None) -> str | None:
    if not pinyin:
        return None
    return CITY.get(pinyin) or CITY.get(pinyin.strip())


def norm_prov(a: str | None) -> str:
    """'Shandong Sheng' / 'Tianjin Shi' / 'Guangxi Zhuangzu Zizhiqu' -> 'Shandong' / 'Tianjin' / 'Guangxi'。

    GeoNames 的 admin1 中文名和拼音混着，还带 Sheng/Shi/Zizhiqu 后缀，
    不规范化就一条都匹配不上（实测：不处理后只有 7 个省能识别）。
    """
    if not a:
        return ""
    s = a.strip()
    for suf in (" Zhuangzu Zizhiqu", " Zizhiqu", " Sheng", " Shi", " Province"):
        s = s.replace(suf, "")
    for word in ("Zhuangzu", "Uygur", "Hui"):
        s = s.replace(word, "")
    return s.strip()


def make_label(city_pinyin, admin1, cc) -> str:
    """拼出地点名。只到市/县，不带省（省单独存 prov 列）。"""
    prov_pinyin = norm_prov(admin1)
    muni = MUNICIPALITY.get(prov_pinyin)
    if muni:
        return muni

    prov = PROV.get(prov_pinyin)
    name_cn = CITY_BY_PROV.get((prov_pinyin, city_pinyin)) or cn_name(city_pinyin)
    # 'Xinghe Chengguanzhen'（兴和城关镇）这类，去掉行政区后缀只留主名
    if not name_cn and city_pinyin:
        base = city_pinyin.replace(" Chengguanzhen", "").replace(" Zhen", "").strip()
        name_cn = CITY.get(base)

    if name_cn:
        return name_cn
    if prov:
        # 城市名翻不出来时，宁可显示省 —— 拼音地名对用户没有检索价值
        return prov
    if city_pinyin:
        return city_pinyin
    if cc and cc != "CN":
        return CC.get(cc, cc)
    return "未知"


# 把乡镇/区级地名归并到地级市。
#
# 为什么需要这一步：GeoNames 的 cities1000 里中国部分收了大量乡镇，
# reverse_geocoder 会返回"离坐标最近的那个点"，于是天水市区的照片被判成
# 「永清·甘肃」（永清镇确实在天水）、黄山脚下被判成「汤口·安徽」。
# 名字没错，但用户看到"永清""汤口"根本不知道是哪儿，筛选栏也没法用。
#
# 归并依据是每个标签的实际坐标中心（`python tools/build_geo.py --stats` 能打出来），
# 不是猜的：例如「永清·甘肃」的坐标是 34.74/106.18，就是天水市区。
# key 用 (省, 地名) 而不是裸地名 —— "西湖" 在杭州和兰州都有，
# "凤凰" 在湖南和三亚都有，只用名字会把湖南凤凰古城的照片并到三亚去。
MERGE = {
    ("甘肃", "永清"): "天水", ("甘肃", "北道"): "天水",
    ("安徽", "龙江"): "黄山", ("安徽", "汤口"): "黄山",
    ("福建", "英村"): "厦门", ("福建", "福建"): "泉州",
    ("河北", "河北"): "张家口", ("河北", "西八里"): "张家口",
    ("河北", "北戴河"): "秦皇岛", ("河北", "昌黎"): "秦皇岛",
    ("河北", "泊头"): "沧州", ("河北", "任丘"): "沧州",
    ("河北", "栾城"): "石家庄",
    ("海南", "海南"): "陵水",
    ("广西", "阳朔"): "桂林", ("广西", "北海"): "北海",
    ("海南", "天涯"): "三亚", ("海南", "凤凰"): "三亚",
    ("山西", "马军营"): "大同", ("山西", "圣人涧"): "运城",
    ("山西", "古魏"): "运城",
    ("江西", "许坊"): "抚州", ("江西", "巴山"): "抚州", ("江西", "江西"): "抚州",
    ("江西", "乐化"): "南昌",
    ("辽宁", "旅顺"): "大连", ("辽宁", "大洼"): "盘锦", ("辽宁", "辽宁"): "锦州",
    ("内蒙古", "毫沁营"): "呼和浩特", ("内蒙古", "兴和"): "乌兰察布",
    ("内蒙古", "卓资山"): "乌兰察布", ("内蒙古", "集宁"): "乌兰察布",
    ("内蒙古", "金盆"): "乌兰察布",
    ("陕西", "雁塔"): "西安", ("陕西", "陕西"): "西安", ("陕西", "唐藏"): "宝鸡",
    ("江苏", "秦虹"): "南京", ("江苏", "五老村"): "南京", ("江苏", "江苏"): "南京",
    ("福建", "鼓楼"): "福州", ("福建", "安泰"): "福州", ("福建", "漳港"): "福州",
    ("安徽", "固镇"): "蚌埠", ("安徽", "安徽"): "合肥",
    ("甘肃", "西湖"): "兰州",
    ("河南", "河南"): "安阳", ("河南", "原武"): "新乡", ("河南", "义马"): "三门峡",
    ("湖北", "湖北"): "武汉", ("广东", "广东"): "湛江",
}

# 归并黑名单：默认全归并到地级市，保证「选一个市」不会漏掉它下面的县
KEEP: set[str] = set()


def make_geo(city_pinyin, admin1, cc) -> tuple[str, str]:
    """返回 (地点标签, 上级行政区)。

    标签是用户在最左侧筛选栏里看到的东西，只到市/县，不带省
    （省单独放 prov 列，否则「厦门·福建」和「厦门」会变成两个选项）。
    """
    prov_pinyin = norm_prov(admin1)
    prov_cn = MUNICIPALITY.get(prov_pinyin) or PROV.get(prov_pinyin)
    if prov_cn is None and cc and cc != "CN":
        prov_cn = CC.get(cc, cc)             # 境外：用国家名当上级
    prov_cn = prov_cn or (CC.get(cc, cc) if cc else "未知")

    label = make_label(city_pinyin, admin1, cc)
    if label not in KEEP:
        label = MERGE.get((prov_cn, label), label)
    if label in MUNICIPALITY.values():
        prov_cn = label                      # 北京/上海 的上级就是自己
    return label, prov_cn


def ensure_table(con):
    # geo 是纯缓存表（能从 assets 的 GPS 完全重算），schema 变了直接重建，
    # 不做 ALTER 迁移——省得为一张派生表写迁移逻辑。
    cols = [r[1] for r in con.execute("PRAGMA table_info(geo)")]
    if cols and "prov" not in cols:
        con.execute("DROP TABLE geo")
        con.commit()
    con.execute("""
        CREATE TABLE IF NOT EXISTS geo (
            lat_r  REAL NOT NULL,
            lon_r  REAL NOT NULL,
            city   TEXT,
            admin1 TEXT,
            cc     TEXT,
            label  TEXT,
            prov   TEXT,
            PRIMARY KEY (lat_r, lon_r)
        )""")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="清空 geo 表重建")
    ap.add_argument("--stats", action="store_true", help="只打印现有分布，不查新点")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    ensure_table(con)
    if args.force:
        con.execute("DELETE FROM geo")
        con.commit()

    if not args.stats:
        have = {(r[0], r[1]) for r in con.execute("SELECT lat_r, lon_r FROM geo")}
        rows = con.execute(
            "SELECT gps_lat, gps_lon FROM assets WHERE gps_lat IS NOT NULL "
            "AND gps_lon IS NOT NULL AND status='ok'").fetchall()
        keys = {(round(la, DD), round(lo, DD)) for la, lo in rows if la and lo}
        todo = sorted(keys - have)
        print(f"有 GPS 的素材 {len(rows):,} 个 → {len(keys):,} 个坐标格子（{DD} 位小数）")
        print(f"已缓存 {len(have):,}，本次需解析 {len(todo):,}")

        if todo:
            import reverse_geocoder as rg
            # mode=1 = 单进程。多进程在 Windows 上要能 pickle 整个解释器状态，
            # 我们这个脚本挂着虚拟环境和中文路径，容易出岔子，不值得为了几秒冒险。
            res = rg.search([(la, lo) for la, lo in todo], mode=1, verbose=False)
            cur = con.cursor()
            cur.executemany(
                "INSERT OR REPLACE INTO geo VALUES (?,?,?,?,?,?,?)",
                [(la, lo, r.get("name"), r.get("admin1"), r.get("cc"))
                 + make_geo(r.get("name"), r.get("admin1"), r.get("cc"))
                 for (la, lo), r in zip(todo, res)])
            con.commit()
            print(f"写入 {len(todo):,} 条")

    total = con.execute("SELECT COUNT(*) FROM geo").fetchone()[0]
    print(f"\ngeo 表共 {total:,} 条")
    dist = list(con.execute(
        "SELECT label, COUNT(*) FROM geo GROUP BY label ORDER BY 2 DESC LIMIT 40"))
    print("\n地点分布（按坐标格子数，前 40）：")
    for lab, n in dist:
        print(f"  {n:>5}  {lab}")

    # 再按素材数统计，这才是用户实际看到的量级
    print("\n按素材数（前 25）：")
    q = """
    SELECT g.label, COUNT(*) AS n
    FROM assets a
    JOIN geo g ON g.lat_r = ROUND(a.gps_lat, 2) AND g.lon_r = ROUND(a.gps_lon, 2)
    WHERE a.status='ok'
    GROUP BY g.label ORDER BY n DESC LIMIT 25
    """
    for lab, n in con.execute(q):
        print(f"  {n:>6}  {lab}")
    con.close()


if __name__ == "__main__":
    main()
