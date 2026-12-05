from app.knowledge.agent import AgentLimits, FlowModels
from app.knowledge.agent_eval import EvalCase, run_case
from tests.unit.test_agent_flow import IntentProvider, _folder_with_files
from tests.unit.test_semantic_questions import session as semantic_session  # noqa: F401


def test_run_case_succeeds_and_rolls_back(semantic_session):  # noqa: F811
    scope, user, folder, _ = _folder_with_files(semantic_session)
    run = run_case(
        semantic_session, IntentProvider(),
        EvalCase("one", "Liste arquivos", ["google_drive"], [("folder", folder.id)], []),
        scope=scope, user_id=user.id, limits=AgentLimits(), models=FlowModels(),
    )
    assert run.error is None
    assert not semantic_session.in_transaction()
