import os
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from src.api.execution import (
    ArtifactResolver,
    CommandTestRunner,
    EnvironmentRegistry,
    GenerationPipeline,
)
from src.api.ai_gen_test import (
    AgenticTestRunner,
    read_mcp_resource,
    validate_mcp_test_case,
    validate_mcp_contract_case,
)
from src.schemas.environment import EnvironmentContract
from src.api.models import (
    ArtifactBundle,
    Health,
    ResultApprovalRequest,
    ScenarioProposal,
    ScenarioRefineRequest,
    ScenarioReview,
    TestEnvironment,
    VerificationAccepted,
    VerificationCreate,
    VerificationResult,
    VerificationRerun,
    VerificationState,
)
from src.api.repository import VerificationRepository
from src.api.feedback_models import FeedbackReportState
from src.api.service import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    VerificationService,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def create_service() -> VerificationService:
    data_root = Path(os.getenv('CO_TEST_DRIVER_DATA_DIR', PROJECT_ROOT / 'data'))
    artifact_root = Path(os.getenv('CO_TEST_DRIVER_ARTIFACT_ROOT', PROJECT_ROOT))
    environment_path = Path(
        os.getenv(
            'CO_TEST_DRIVER_ENVIRONMENTS', PROJECT_ROOT / 'test-environments.toml'
        )
    )
    repository = VerificationRepository(data_root / 'verifications.db')
    resolver = ArtifactResolver(artifact_root)
    environments = EnvironmentRegistry(environment_path, repository)
    interface_provider = _interface_provider(environments)
    validation_provider = _validation_provider(environments)
    return VerificationService(
        repository,
        GenerationPipeline(resolver, interface_provider, validation_provider, _contract_provider(environments)),
        CommandTestRunner(resolver),
        environments,
        data_root / 'verifications',
        AgenticTestRunner(resolver),
    )


def _interface_provider(environments: EnvironmentRegistry):
    def read(environment_id: str) -> tuple[str, str]:
        config = environments.get(environment_id)
        url = config.resource_url or config.url
        if url is None:
            raise ValueError(f'MCPリソースURLが設定されていません: {environment_id}')
        uri = config.interface_resource_uri
        return uri, read_mcp_resource(url, uri, config.timeout_seconds)

    return read


def _validation_provider(environments: EnvironmentRegistry):
    def validate(
        environment_id: str, test_case, contract: EnvironmentContract | None = None,
    ) -> dict | None:
        config = environments.get(environment_id)
        if contract is not None and contract.execution is not None and config.backend != 'command':
            return validate_mcp_contract_case(config.url, test_case, contract, config.timeout_seconds)
        if config.backend != 'ai-gen-test' or config.url is None:
            return None
        return validate_mcp_test_case(config.url, test_case, config.timeout_seconds)

    return validate


def _contract_provider(environments: EnvironmentRegistry):
    def read(environment_id: str) -> tuple[str, str] | None:
        config = environments.get(environment_id)
        if config.contract_resource_uri is None:
            return None
        uri = config.contract_resource_uri
        content = read_mcp_resource(config.resource_url or config.url, uri, config.timeout_seconds)
        contract = EnvironmentContract.model_validate_json(content)
        if config.backend == 'mcp-contract' and contract.execution is None:
            raise ValueError('mcp-contract環境の契約にはexecutionが必要です')
        return uri, content

    return read


def create_app(service: VerificationService | None = None) -> FastAPI:
    api = FastAPI(title='Co-Test Driver API', version='0.1.0')
    api.state.verifications = service or create_service()
    api.router.add_event_handler('shutdown', api.state.verifications.close)
    _register_routes(api)
    _register_feedback_routes(api)
    _mount_web_ui(api)
    return api


def _mount_web_ui(api: FastAPI) -> None:
    web_root = PROJECT_ROOT / 'web' / 'dist'
    if web_root.is_dir():
        api.mount('/ui', StaticFiles(directory=web_root, html=True), name='ui')


def _service(api: FastAPI) -> VerificationService:
    return api.state.verifications


def _register_routes(api: FastAPI) -> None:

    @api.get('/health', response_model=Health)
    def health() -> Health:
        return Health()

    @api.get('/test-environments', response_model=list[TestEnvironment])
    def test_environments() -> list[TestEnvironment]:
        return _service(api).environments.list()

    @api.post(
        '/verifications',
        response_model=VerificationAccepted,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def create_verification(request: VerificationCreate) -> VerificationAccepted:
        return _call(_service(api).create, request)

    @api.get('/verifications/{verification_id}', response_model=VerificationState)
    def get_verification(verification_id: str) -> VerificationState:
        return _call(_service(api).get, verification_id)

    @api.get(
        '/verifications/{verification_id}/result', response_model=VerificationResult
    )
    def get_result(verification_id: str) -> VerificationResult:
        return _call(_service(api).result, verification_id)

    @api.get(
        '/verifications/{verification_id}/artifacts', response_model=ArtifactBundle
    )
    def get_artifacts(verification_id: str) -> ArtifactBundle:
        return _call(_service(api).artifacts, verification_id)

    @api.get(
        '/verifications/{verification_id}/scenarios', response_model=ScenarioReview
    )
    def get_scenarios(verification_id: str) -> ScenarioReview:
        return _call(_service(api).scenarios, verification_id)

    @api.post(
        '/verifications/{verification_id}/scenarios/messages',
        response_model=ScenarioProposal | ScenarioReview,
    )
    def refine_scenarios(
        verification_id: str, request: ScenarioRefineRequest
    ) -> ScenarioProposal | ScenarioReview:
        return _call(_service(api).refine_scenarios, verification_id, request)

    @api.post(
        '/verifications/{verification_id}/scenarios/proposals/{proposal_id}/accept',
        response_model=ScenarioReview,
    )
    def accept_scenario_proposal(
        verification_id: str, proposal_id: str
    ) -> ScenarioReview:
        return _call(
            _service(api).accept_scenario_proposal, verification_id, proposal_id
        )

    @api.post(
        '/verifications/{verification_id}/scenarios/proposals/{proposal_id}/reject',
        response_model=ScenarioProposal,
    )
    def reject_scenario_proposal(
        verification_id: str, proposal_id: str
    ) -> ScenarioProposal:
        return _call(
            _service(api).reject_scenario_proposal, verification_id, proposal_id
        )

    @api.post(
        '/verifications/{verification_id}/cancel',
        response_model=VerificationState,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def cancel_verification(verification_id: str) -> VerificationState:
        return _call(_service(api).cancel, verification_id)

    @api.post(
        '/verifications/{verification_id}/approve',
        response_model=VerificationAccepted,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def approve_verification(verification_id: str) -> VerificationAccepted:
        return _call(_service(api).approve, verification_id)

    @api.post(
        '/verifications/{verification_id}/scenarios/approve',
        response_model=VerificationAccepted,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def approve_scenarios(verification_id: str) -> VerificationAccepted:
        return _call(_service(api).approve_scenarios, verification_id)

    @api.post(
        '/verifications/{verification_id}/result-approval',
        response_model=VerificationAccepted,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def approve_result(
        verification_id: str, request: ResultApprovalRequest
    ) -> VerificationAccepted:
        return _call(_service(api).approve_result, verification_id, request)

    @api.post(
        '/verifications/{verification_id}/rerun',
        response_model=VerificationAccepted,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def rerun_verification(
        verification_id: str, request: VerificationRerun
    ) -> VerificationAccepted:
        return _call(_service(api).rerun, verification_id, request)


def _register_feedback_routes(api: FastAPI) -> None:
    base = '/verifications/{verification_id}/feedback-reports'

    @api.post(base, response_model=FeedbackReportState, status_code=202)
    def create_feedback_report(verification_id: str) -> FeedbackReportState:
        return _call(_service(api).feedback_reports.create, verification_id)

    @api.get(base, response_model=list[FeedbackReportState])
    def list_feedback_reports(verification_id: str) -> list[FeedbackReportState]:
        return _call(_service(api).feedback_reports.list, verification_id)

    @api.get(base + '/{report_id}', response_model=FeedbackReportState)
    def get_feedback_report(verification_id: str, report_id: str) -> FeedbackReportState:
        return _call(_service(api).feedback_reports.get, verification_id, report_id)

    @api.get(base + '/{report_id}/download')
    def download_feedback_report(
        verification_id: str, report_id: str, format: Literal['markdown', 'json'],
    ) -> FileResponse:
        path = _call(_service(api).feedback_reports.download, verification_id, report_id, format)
        media_type = 'text/markdown' if format == 'markdown' else 'application/json'
        return FileResponse(path, media_type=media_type, filename=path.name)


def _call(function, *args):
    try:
        return function(*args)
    except NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except InvalidRequestError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


app = create_app()
