"""DefaultAgent with issue-local context, repository retrieval, repair feedback, governance and verification."""

import time
from collections.abc import Callable

from litellm.exceptions import BadRequestError
from pydantic import Field

from minisweagent.agents.default import AgentConfig, DefaultAgent
from minisweagent.exceptions import Submitted
from minisweagent.optimization.context_manager import ContextConfig, ContextManager
from minisweagent.optimization.feedback_manager import FeedbackConfig, FeedbackManager
from minisweagent.optimization.policy_guard import PolicyConfig, PolicyDecision, PolicyGuard
from minisweagent.optimization.repo_profile import RepoProfile, RepoProfileConfig
from minisweagent.optimization.repo_search import RepoSearch, RetrievalConfig
from minisweagent.optimization.verification_gate import VerificationConfig, VerificationGate


class EnhancedAgentConfig(AgentConfig):
    cost_limit: float = 0
    context: ContextConfig = Field(default_factory=ContextConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    feedback: FeedbackConfig = Field(default_factory=FeedbackConfig)
    profile: RepoProfileConfig = Field(default_factory=RepoProfileConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)


class EnhancedAgent(DefaultAgent):
    def __init__(
        self,
        *args,
        config_class: type = EnhancedAgentConfig,
        approval_callback: Callable[[PolicyDecision], bool] | None = None,
        **kwargs,
    ):
        super().__init__(*args, config_class=config_class, **kwargs)
        self.approval_callback = approval_callback
        self.feedback_manager = FeedbackManager(self.config.feedback)
        self.context_manager = ContextManager(self.config.context, self.model, feedback_manager=self.feedback_manager)
        self.repo_search = RepoSearch(self.config.retrieval)
        self.repo_profile = RepoProfile(self.config.profile)
        self.policy_guard = PolicyGuard(self.config.policy)
        self.verification_gate = VerificationGate(self.config.verification)

    def run(self, task: str = "", **kwargs) -> dict:
        self.feedback_manager = FeedbackManager(self.config.feedback)
        self.context_manager = ContextManager(self.config.context, self.model, task, self.feedback_manager)
        self.cost = 0.0
        self.n_calls = 0
        self.n_consecutive_format_errors = 0
        self._start_time = time.time()
        self.extra_template_vars = {}
        self.repo_search = RepoSearch(self.config.retrieval)
        self.repo_search.install(self.env)
        self.repo_profile = RepoProfile(self.config.profile)
        self.repo_profile.collect(self.env)
        self.policy_guard = PolicyGuard(self.config.policy)
        self.verification_gate = VerificationGate(self.config.verification)
        return super().run(task, **kwargs)

    def _render_template(self, template: str) -> str:
        rendered = super()._render_template(template)
        if template == self.config.system_template:
            return rendered + self.repo_profile.prompt() + self.repo_search.prompt()
        return rendered

    def add_messages(self, *messages: dict) -> list[dict]:
        added = super().add_messages(*messages)
        self.context_manager.ingest(self.messages)
        return added

    def get_model_messages(self) -> list[dict]:
        return self.context_manager.build(self.messages)

    def execute_actions(self, message: dict) -> list[dict]:
        outputs = []
        for action in message.get("extra", {}).get("actions", []):
            if self.policy_guard.config.enabled:
                decision = self.policy_guard.check(
                    action, step=self.n_calls, approval_callback=self.approval_callback
                )
                if decision.blocked:
                    outputs.append(
                        self.process_action_output(
                            action,
                            {
                                "output": decision.blocked_message(),
                                "returncode": 126,
                                "exception_info": "",
                                "extra": {"policy_decision": decision.serialize()},
                            },
                        )
                    )
                    continue
            try:
                raw_output = self.env.execute(action)
            except Submitted as submitted:
                if not self.verification_gate.config.enabled:
                    raise
                exit_msg = submitted.messages[0] if submitted.messages else {}
                submission = exit_msg.get("extra", {}).get("submission", exit_msg.get("content", ""))
                report = self.verification_gate.verify(self.env, submission=str(submission))
                if report.passed or report.bypassed:
                    if submitted.messages:
                        submitted.messages[0].setdefault("extra", {})["verification"] = report.serialize()
                    raise
                outputs.append(
                    self.process_action_output(
                        action,
                        {
                            "output": report.feedback_message(),
                            "returncode": 1,
                            "exception_info": "",
                            "extra": {"verification": report.serialize()},
                        },
                    )
                )
                continue
            outputs.append(self.process_action_output(action, raw_output))
        return self.add_messages(*self.model.format_observation_messages(message, outputs, self.get_template_vars()))

    def process_action_output(self, action: dict, output: dict) -> dict:
        return self.feedback_manager.prepare(action, super().process_action_output(action, output))

    def query(self) -> dict:
        try:
            return super().query()
        except BadRequestError as error:
            if not self.context_manager.recover_raw_history(self.messages, str(error)):
                raise
            return super().query()

    def serialize(self, *extra_dicts) -> dict:
        return super().serialize(
            {
                "context_engineering": self.context_manager.serialize(),
                "repository_retrieval": self.repo_search.serialize(),
                "repository_profile": self.repo_profile.serialize(),
                "feedback_guided_repair": self.feedback_manager.serialize(),
                "policy_governance": self.policy_guard.serialize(),
                "verification_gate": self.verification_gate.serialize(),
            },
            *extra_dicts,
        )
