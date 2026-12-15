"""编排节点 → 界面文案。

节点名（``inspect_assets`` 之类）是代码标识，出现在界面上等于让用户读源码。
这张表是**唯一**的翻译来源：worker 发事件用它，API 返回执行步骤也用它，
两边各写一份迟早会漂移成「运行轨迹里中文，步骤详情里英文」。
"""

from __future__ import annotations

#: 节点 → 中文标签。新增节点必须在这里登记，否则界面会退回显示节点名。
NODE_LABELS: dict[str, str] = {
    "initialize": "初始化运行",
    "inspect_assets": "检查素材",
    "capability_router": "确定可用能力",
    "plan_video_analysis": "制定视频分析计划",
    "plan_image_analysis": "制定单图分析计划",
    "plan_transcript": "制定转写处理计划",
    "transcribe_audio": "语音转写",
    "ingest_transcript": "写入转写证据",
    "observe_media": "逐帧画面观察",
    "observe_image": "画面观察",
    "validate_observations": "校验观察结果",
    "repair_observations": "重试观察",
    "compute_metrics": "计算指标",
    "narrate_report": "生成结论表述",
    "revise_report": "修订表述",
    "verify_claims": "过结论校验门",
    "create_review_items": "生成人工复核项",
    "publish_report": "发布产物",
    "fail_job": "终止任务",
}


def node_label(node: str) -> str:
    """取节点的中文标签；未登记的节点原样返回，便于第一时间发现遗漏。"""

    return NODE_LABELS.get(node, node)


#: 节点 → 三智能体角色。与 `packages/agent_runtime/architecture.py` 的契约一致：
#: 观测者可以调模型但**不能写数字**，计算者反过来；表述者也调模型，但不能写数字、
#: 不能推断因果。校验门与发布不属于任何角色，是横切的两道关口，单列成 ``gate``。
NODE_ROLES: dict[str, str] = {
    "initialize": "observer",
    "inspect_assets": "observer",
    "capability_router": "observer",
    "plan_video_analysis": "observer",
    "plan_image_analysis": "observer",
    "plan_transcript": "observer",
    "transcribe_audio": "observer",
    "observe_media": "observer",
    "observe_image": "observer",
    "validate_observations": "observer",
    "repair_observations": "observer",
    "ingest_transcript": "observer",
    "compute_metrics": "calculator",
    "narrate_report": "narrator",
    "revise_report": "narrator",
    "verify_claims": "gate",
    "create_review_items": "gate",
    "publish_report": "gate",
    "fail_job": "gate",
}

#: 角色 → 界面名。界面不出现 observer/calculator/narrator 这种内部代号。
ROLE_LABELS: dict[str, str] = {
    "observer": "观测者",
    "calculator": "计算者",
    "narrator": "表述者",
    "gate": "校验门",
}

#: 角色 → 一句话职责。放在界面上，用户才知道「这一步为什么归它」。
ROLE_DUTIES: dict[str, str] = {
    "observer": "看素材、出观察；可以调模型，但不写任何数字",
    "calculator": "只算指标：确定性代码，不调模型",
    "narrator": "把结果写成话；可以调模型，但不写数字、不推断因果",
    "gate": "横切关口：校验结论、生成复核项、发布或拦下",
}


def node_role(node: str) -> str:
    """取节点所属角色；未登记的节点归到 ``gate``（宁可算关口，也不假装是谁的产出）。"""

    return NODE_ROLES.get(node, "gate")

