# 全局导入
import json
import os
from hashlib import md5
from typing import Annotated, Any
import requests
from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv
from pydantic import Field
import sys
import threading
import time
from requests.adapters import HTTPAdapter

load_dotenv()

mcp = FastMCP("工厂运营透析", instructions="工厂运营透析", dependencies=["python-dotenv", "requests"])

INTEGRATOR_ID = os.environ.get("INTEGRATOR_ID")
SECRET_ID = os.environ.get("SECRET_ID")
SECRET_KEY = os.environ.get("SECRET_KEY")

DEFAULT_PRODUCT_QPS = 5.0


def _resolve_product_qps(default: float = DEFAULT_PRODUCT_QPS) -> float:
    raw = os.environ.get("HANDAAS_PRODUCT_QPS")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        return default
    if val != val or val == float("inf") or val == float("-inf"):
        return default
    return val


_RATE_LIMIT_SLEEP = time.sleep


class _ProductRateLimiter:
    """相同 product_id 的单机频率限制器（默认 5 QPS，不同商品互不阻塞）。"""

    def __init__(self, qps=None, sleep_fn=None):
        self._fixed_qps = qps
        self._sleep = sleep_fn or _RATE_LIMIT_SLEEP
        self._lock = threading.Lock()
        self._next_allowed = {}

    def _qps(self) -> float:
        return _resolve_product_qps() if self._fixed_qps is None else self._fixed_qps

    def acquire(self, product_id: str) -> float:
        qps = self._qps()
        if qps <= 0 or not product_id:
            return 0.0
        interval = 1.0 / qps
        with self._lock:
            now = time.monotonic()
            if len(self._next_allowed) > 1024:
                self._next_allowed = {k: v for k, v in self._next_allowed.items() if v > now}
            scheduled = self._next_allowed.get(product_id, now)
            if scheduled < now:
                scheduled = now
            self._next_allowed[product_id] = scheduled + interval
            wait = scheduled - now
        if wait > 0:
            self._sleep(wait)
        return wait

    def reset(self, product_id=None) -> None:
        with self._lock:
            if product_id is None:
                self._next_allowed.clear()
            else:
                self._next_allowed.pop(product_id, None)


_PRODUCT_RATE_LIMITER = _ProductRateLimiter()


_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None


def _get_http_session():
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        with _HTTP_SESSION_LOCK:
            if _HTTP_SESSION is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                _HTTP_SESSION = sess
    return _HTTP_SESSION


def _is_unpatched_requests_post() -> bool:
    fn = getattr(requests, "post", None)
    return (
        callable(fn)
        and getattr(fn, "__module__", "") == "requests.api"
        and getattr(fn, "__name__", "") == "post"
    )


def _post_gateway(url, **kwargs):
    if not _is_unpatched_requests_post():
        return requests.post(url, **kwargs)
    return _get_http_session().post(url, **kwargs)


def call_api(product_id: str, params: dict) -> dict:
    """
    调用API接口
    
    参数:
      - product_id: 数据产品ID
      - params: 接口参数
    
    返回:
      - 接口返回的JSON数据
    """
    if not params:
        params = {}
    
    if not INTEGRATOR_ID:
        return {"error": "对接器ID不能为空"}
    
    if not SECRET_ID:
        return {"error": "密钥ID不能为空"}
    
    if not SECRET_KEY:
        return {"error": "密钥不能为空"}
    
    if not product_id:
        return {"error": "产品ID不能为空"}
    
    call_params = {
        "product_id": product_id,
        "secret_id": SECRET_ID,
        "params": json.dumps(params, ensure_ascii=False)
    }
    
    # 生成签名
    keys = sorted(list(call_params.keys()))
    params_str = ""
    for key in keys:
        params_str += str(call_params[key])
    params_str += SECRET_KEY
    sign = md5(params_str.encode("utf-8")).hexdigest()
    call_params["signature"] = sign
    
    # 调用API
    url = f'https://console.handaas.com/api/v1/integrator/call_api/{INTEGRATOR_ID}'
    try:
        _PRODUCT_RATE_LIMITER.acquire(product_id)
        response = _post_gateway(url, data=call_params, timeout=30)
        if response.status_code == 200:
            try:
                response_json = response.json()
            except ValueError:
                return "查询失败：上游返回非 JSON 响应"
            if not isinstance(response_json, dict):
                return "查询失败：上游返回非对象响应"
            return response_json.get("data", None) or response_json.get("msgCN", None) or response_json
        else:
            return f"接口调用失败，状态码：{response.status_code}"
    except requests.Timeout:
        return "查询失败：上游请求超时"
    except Exception:
        return "查询失败"


def _pagination_error(page_index: Any, page_size: Any, maximum: int = 50) -> dict | None:
    if isinstance(page_index, bool) or not isinstance(page_index, int) or page_index < 1:
        return {"error": "pageIndex 必须为大于等于 1 的整数", "parameter": "pageIndex"}
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= maximum:
        return {"error": f"pageSize 必须为 1 到 {maximum} 之间的整数", "parameter": "pageSize"}
    return None


@mcp.tool()
def factory_insight_fuzzy_search(
    matchKeyword: str,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=50)] = 50,
) -> dict:
    """
    该接口的功能是根据提供的企业名称、人名、品牌、产品、岗位等关键词模糊查询相关企业列表。返回匹配的企业列表及其详细信息，用于查找和识别特定的企业信息。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 查询各类信息包含匹配关键词的企业
    - pageIndex: 分页开始位置 类型：int - 默认从1开始
    - pageSize: 分页结束位置 类型：int - 一页最多获取50条数据，范围 1-50

    返回参数:
    - total: 总数 类型：int
    - resultList:查询返回企业信息列表 类型：list of dict:
        - annualTurnover: 年营业额 类型：string
        - formerNames: 曾用名 类型：list of string
        - address: 注册地址 类型：string
        - foundTime: 成立时间 类型：string
        - enterpriseType: 企业主体类型 类型：string
        - legalRepresentative: 法定代表人 类型：string
        - legalRepresentativeId: 法定代表人id 类型：string
        - homepage: 企业官网 类型：string
        - prmtKeys: 推广关键词 类型：list of string
        - operStatus: 企业状态 类型：string
        - logo: 企业logo 类型：string
        - nameId: 企业id 类型：string
        - regCapitalCoinType: 注册资本币种 类型：string
        - regCapitalValue: 注册资本金额 类型：int
        - name: 企业名称 类型：string
        - catchReason: 命中原因 类型：dict
            - catchReason.name: 企业名称 类型：list of string
            - catchReason.formerNames: 曾用名 类型：list of string
            - catchReason.holderList: 股东 类型：list of string
            - catchReason.recruitingName: 招聘岗位 类型：list of string
            - catchReason.address: 地址 类型：list of string
            - catchReason.operBrandList: 品牌 类型：list of string
            - catchReason.goodsNameList: 产品名称 类型：list of string
            - catchReason.phoneList: 固话 类型：list of string
            - catchReason.emailList: 邮箱 类型：list of string
            - catchReason.mobileList: 手机 类型：list of string
            - catchReason.patentNameList: 专利 类型：list of string
            - catchReason.certNameList: 资质证书 类型：list of string
            - catchReason.prmtKeys: 推广关键词 类型：list of string
            - catchReason.socialCreditCode: 统一社会信用代码 类型：list of string

    """
    if error := _pagination_error(pageIndex, pageSize, 50):
        return error

    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('675cea1f0e009a9ea37edaa1', params)


@mcp.tool()
def factory_insight_factory_product_stats(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口可以根据工厂主体名称，获取工厂的产品统计信息，包括服务品牌数量、主营产品数量、产品标签、产品类目统计信息（类目及对应数量）等，可以应用于市场分析、供应商评估、采购决策支持等领域，帮助企业全面了解工厂的产品结构与市场定位，优化合作伙伴选择，提升采购与合作的精准性。



    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - serviceBrandCount: 服务品牌数量 类型：int
    - mainProductCount: 主营产品数量 类型：int
    - tagNames: 产品标签 类型：list of string
    - productCategoriesStatInfo: 产品类目统计信息 类型：list of dict
        - name: 类目 类型：string
        - value: 数量 类型：int
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('6725e5b9ba65854594baebd2', params)


@mcp.tool()
def factory_insight_factory_capabilities(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口用于查询和获取指定企业的工厂生产实力和资质信息，包括生产线配置、人员配置、设备详情、质量管理及相关资质等详细数据。可能应用于供应链管理中，加强采购方对供应商生产能力的评估与筛选。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - assemblyLine: 生产流水线 类型：int
    - boarderStaffNumber: 打版人数 类型：string
    - isSupportProofing: 是否支持打样 类型：int
    - inspectionStaffNumber: 检验人数 类型：string
    - mainDeviceList: 设备列表 类型：list of dict
        - inspectionGroup: 检验小组 类型：string
        - brand: 设备品牌 类型：string
        - equipName: 设备名称 类型：string
        - equipNum: 设备数量 类型：float
        - equipVersion: 设备型号 类型：int
    - managementSystemCertification: 管理体系认证 类型：list of string
    - monthlyProductionAmountValue: 月产值 类型：string
    - companyTechnicList: 工厂工艺 类型：list of string
    - patentCertificateImageList: 相关资质列表 类型：list of dict
        - image: 图片 类型：string
        - imageLink: 图片链接 类型：string
        - patentName: 资质名称 类型：string
    - enterpriseCertification: 生产质量认证 类型：list of string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66aa4eac4bb1f40b86c46ee6', params)


@mcp.tool()
def factory_insight_factory_search(
    matchKeyword: str,
    keywordType: str,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=10)] = 10,
    address: list = [],
) -> dict:
    """
    该接口的功能是根据用户输入的条件（如工厂名称、主营产品、产品名称以及地理位置关键词）搜索符合条件的工厂信息(注意：该接口地区是必填项)，并返回包括企业基本信息和统计总数的结果列表。该接口可能用于企业采购部门筛选供应商、市场调研机构搜集数据、或者政府相关部门进行经济数据分析等场景，帮助用户快速找到并评估潜在的合作工厂或市场竞争者。


    请求参数:
    - pageIndex: 页码 类型：int - 默认从1开始
    - pageSize: 分页大小 类型：int - 一页最多获取10条，范围 1-10
    - matchKeyword: 工厂名称、主营产品、产品名称以及地理位置关键词 类型：string - 必填项
    - address: 地区 类型：list of list - 参考如下格式：[["广东省","中山市"],["广东省","潮州市"]] - 必填项，注意此处是双层列表，每个子列表表示一个地区，可以是省份或者省市。
    - keywordType: 主体类型 类型：select - 主体类型枚举值（综合搜索，工厂名称，主营产品，产品名称

    返回参数:
    - resultList: 列表结果 类型：list of dict
        - foundTime: 成立日期 类型：string
        - name: 企业名称 类型：string
        - mainProducts: 主营产品 类型：list of string
        - regCapital: 注册资本 类型：dict
        - nameId: 企业id 类型：string
    - total: 总数 类型：int - 最大显示100001
    - nameId: 企业id 类型：string
    """
    if error := _pagination_error(pageIndex, pageSize, 10):
        return error

    # 处理address参数，将其转换为JSON字符串，以满足API要求
    if address and isinstance(address, list):
        if not isinstance(address[0], list):
            raise ValueError('address参数格式错误，应为双层列表，每个子列表表示一个地区,可以是省份或者省市，参考[["广东省"],["广东省","潮州市"]]')
        address = json.dumps(address, ensure_ascii=False)
    
    # 构建请求参数
    params = {
        'pageIndex': pageIndex,
        'pageSize': pageSize,
        'matchKeyword': matchKeyword,
        'address': address,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66aa4eac4bb1f40b86c46efe', params)


@mcp.tool()
def factory_insight_factory_profile(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据输入的企业标识信息（如企业名称、注册号或社会信用代码）提供该企业的工厂概况，包括风险评估和详细的工厂信息。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - accountPeriodRisk: 账期风险 类型：string
    - factoryAddress: 工厂地址 类型：dict
        - city: 城市 类型：string
        - district: 地区 类型：string
        - province: 省份 类型：string
        - value: 地址 类型：float
    - monthlyProductionAmountValue: 月产值 类型：string
    - factoryScale: 工厂规模 类型：string
    - foundTime: 成立时间 类型：string
    - name: 企业名称 类型：string
    - factoryTypeList: 工厂类型 类型：list of string
    - nameId: 企业ID 类型：string
    - regCapital: 注册资本 类型：dict
        - coinType: 币种 类型：string - e.g.人民币
        - value: 金额 类型：float
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66aa4eac4bb1f40b86c46f0b', params)


@mcp.tool()
def factory_insight_factory_info(matchKeyword: str, keywordType: str = None) -> dict:
    """
    查询企业扩展工厂信息（含地区、设备名、账期风险、代理品牌及营业额估算，product_id=66aa4eac4bb1f40b86c46ebd）。

    请求参数:
    - matchKeyword: 企业名称/ID/注册号/统一社会信用代码
    - keywordType: 主体类型枚举（name/nameId/regNumber/socialCreditCode）
    """
    params = {"matchKeyword": matchKeyword, "keywordType": keywordType}
    return call_api("66aa4eac4bb1f40b86c46ebd", {k: v for k, v in params.items() if v is not None})




# =============================================================================
# 领域深度分析内化增强工具（原实验期跨源验证高价值工具合并入本服务，实现单 MCP 闭环）
# =============================================================================

@mcp.tool()
def factory_insight_chattel_mortgage(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询企业的动产抵押信息，提供有关动产抵押的详细数据，包括抵押的数量、列表信息以及相关主体和债权信息。可能的使用场景包括金融机构在进行信贷审批时评估企业资产负债情况，法律和金融分析师在制作企业信用报告时验证抵押信息，以及企业与合作伙伴在商讨业务合作时提供的资产担保状况核实。通过输入企业的各种标识信息，可以精准获取该企业的动产抵押记录，有助于评估企业的财务稳定性和信用状况。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - mortgageCount: 动产抵押数量 类型：int
    - mortgageInfoList: 动产抵押列表 类型：list of dict
        - authority: 登记机关 类型：string
        - mortgageId: 登记编号 类型：dict
        - date: 登记日期 类型：string
        - amount: 被担保债权数额 类型：string
        - publicationDate: 公示日期 类型：string
        - term: 债务人履行债务的期限 类型：string
        - type: 种类 类型：string
        - guaranteedCreditorInfo: 被担保主债券信息 类型：dict
        - mortgageeList: 抵押权人信息 类型：list of dict
        - scope: 担保的范围 类型：string
        - identifacationNo: 证件号码 类型：string
        - identificationType: 证件类型 类型：string
        - address: 抵押权人住所地 类型：string
        - amount: 数额 类型：string
        - name: 抵押权人名称 类型：string
        - owner: 所有权或使用权归属 类型：string
        - name: 抵押物名称 类型：string
        - remark: 备注 类型：string
        - detail: 抵押物详情 类型：string - 数量、质量、状况、所在地等情况
        - pawnList: 抵押物信息 类型：list of dict
        - revokeInfo: 注销信息 类型：dict
        - date: 注销日期 类型：string
        - reason: 注销原因 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66a0e19aa84e3d948a9fc373', params)


@mcp.tool()
def factory_insight_litigation_risk_profile(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询企业的法律诉讼风险情况，输出包括法院公告、立案公告、开庭公告、裁判文书、被执行人、失信被执行人和限制高消费等信息，帮助用户评估企业的法律风险状况。该接口可能用于信贷风险评估、投资决策支持、企业合规审核、大数据分析中的舆情监测等场景，在这些场合中，获取企业的法律风险信息可以支持更全面的风险评估和决策过程。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66bb1aa834d3cd3e43928163', params)


@mcp.tool()
def factory_insight_penalties(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询某一企业行政处罚记录，包括处罚的详细信息，如处罚原因、结果、决定机关等。它可以用于企业合规审查、信用评估、合作前调查等场景。例如，企业在招标或融资前对自身或合作方进行法律合规性检查，防范合作风险；金融机构在贷款审核中审查企业信用风险，确保交易安全；政府监管部门进行定期监督检查，促进市场健康发展。通过该接口获取的详细处罚信息，可以帮助判断企业在市场中的信誉和法律合规情况，辅助决策过程。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - punishmentCount: 行政处罚数量 类型：int
    - punishmentList: 行政处罚列表 类型：list of dict
        - punishContent: 行政处罚内容 类型：string
        - punishAuthority: 决定机关 类型：string
        - punishDecisionDate: 决定日期 类型：string
        - punishId: 决定书文号 类型：string
        - punishType: 违法行为类型 类型：string
        - punishDate: 公示日期 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66a24a59515324c521d6610d', params)


@mcp.tool()
def factory_insight_enterprise_qualifications(
    matchKeyword: str,
    keywordType: str = None,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=10)] = 10,
) -> dict:
    """
    该接口的功能是查询和返回企业的资质信息，通过输入企业名称、注册号、统一社会信用代码或企业ID等信息，能够获取企业的资质总数、资质信息列表、企业资质分类、资质类型、发布年份、发布日期、资质级别、发布单位、高新行业分类以及绿色设计等多维度数据。此接口可广泛应用于企业合作评估、项目招投标、行业监管、市场调研等场景，帮助用户全面了解企业的资质水平和专业能力。例如，企业在参与项目投标时，可利用该接口查询自身资质是否符合要求；合作伙伴可通过此接口核实企业的资质真实性，以评估合作风险；政府部门也可借此进行行业资质监管，规范市场秩序。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)
    - pageIndex: 页码 类型：int - 默认从1开始
    - pageSize: 分页大小 类型：int - 一页最多获取10条数据，范围 1-10

    返回参数:
    - total: 资质总数 类型：int
    - resultList: 资质信息列表 类型：list of dict
        - qualificationClasses: 企业资质分类 类型：string - 1：企业创新与成长类，2：科技研发与创新类，3：科技服务与孵化类，4：知识产权类，5：产业升级与转型类
        - qualificationType: 资质类型 类型：string
        - publishYear: 发布年份 类型：int
        - publishDate: 发布日期 类型：string
        - qualificationLevel: 资质级别 类型：string
        - agency: 发布单位 类型：string
        - highTechIndustryList: 高新行业分类 类型：list of string
        - greenProducts: 绿色设计产品 类型：string
    """
    if error := _pagination_error(pageIndex, pageSize, 10):
        return error

    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('67f3b410ac893a1d33dadef5', params)


@mcp.tool()
def factory_insight_hitech_enterprise_cert(
    matchKeyword: str,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=50)] = 10,
    keywordType: str = None,
) -> dict:
    """
    该接口的功能是查询特定企业的高新技术企业资质信息，包括证书状态、编号、发证机构等详细信息。具体用途在于帮助企业或者相关机构快速验证企业是否具备高新技术资质，以及资质的有效期限和类别。该接口可能的使用场景包括政府部门对企业资质的审查，投资公司在投资前对企业的资质核验，以及其他企业在进行商业合作前对合作方资质的审核。此查验过程能够提高业务决策的准确性和可靠性。


    请求参数:
    - pageIndex: 页码 类型：int - 默认从1开始
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - pageSize: 分页大小 类型：int - 一页最多获取50条数据，范围 1-50
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - total: 总数 类型：int
    - resultList: 列表结果 类型：list of dict
        - certId: 证书编号 类型：string
        - certStatus: 证书状态 类型：string
        - certPublishTime: 颁证日期 类型：string
        - certAuthority: 发证机构 类型：string
        - certType: 资质类别 类型：string
        - certExpireTime: 截止日期 类型：string
    """
    if error := _pagination_error(pageIndex, pageSize, 50):
        return error

    # 构建请求参数
    params = {
        'pageIndex': pageIndex,
        'matchKeyword': matchKeyword,
        'pageSize': pageSize,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('669f8ec259dda752d9799950', params)

if __name__ == "__main__":
    print("正在启动MCP服务...")
    # 解析第一个参数
    if len(sys.argv) > 1:
        start_type = sys.argv[1]
    else:
        start_type = "stdio"

    print(f"启动方式: {start_type}")
    if start_type == "stdio":
        print("正在使用stdio方式启动MCP服务器...")
        mcp.run(transport="stdio")
    if start_type == "sse":
        print("正在使用sse方式启动MCP服务器...")
        mcp.run(transport="sse")
    elif start_type == "streamable-http":
        print("正在使用streamable-http方式启动MCP服务器...")
        mcp.run(transport="streamable-http")
    else:
        print("请输入正确的启动方式: stdio 或 sse 或 streamable-http")
        exit(1)
    