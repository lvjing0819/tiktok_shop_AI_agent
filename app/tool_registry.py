"""Static, reviewed tool definitions shared by planning and execution."""
from dataclasses import dataclass
from typing import Callable
from jsonschema import Draft202012Validator


class ExecutionError(Exception):
    def __init__(self, message, *, failure_code=None):
        super().__init__(message)
        if failure_code:self.failure_code=failure_code


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    agents: tuple[str, ...]
    schema: dict
    handler: Callable
    effect: str = 'read'
    timeout_seconds: int = 90
    available: bool = True
    version: str = '1'
    output_schema: dict | None = None
    execution: str = 'trusted_service'
    sandbox_job: str | None = None

    def __post_init__(self):
        Draft202012Validator.check_schema(self.schema)
        if self.output_schema:Draft202012Validator.check_schema(self.output_schema)
        jobs={'trusted_service':None,'service_with_sandbox':'pricing_v1','service_with_api_sandbox':'api_gateway_v1','sandbox_file':'file_read_v1','sandbox_code':'code_execute_v1','sandbox_command':'file_command_v1'}
        if self.execution not in jobs or self.sandbox_job!=jobs[self.execution]:raise ValueError('Invalid execution policy')
        if self.effect not in ('read', 'draft', 'external_write'):
            raise ValueError('Unknown tool effect')

    def public(self):
        return {**{k: getattr(self, k) for k in ('name', 'description', 'agents', 'schema', 'effect', 'timeout_seconds', 'available', 'version', 'output_schema', 'execution', 'sandbox_job')},
                'requires_code_authorization':self.execution=='sandbox_code',
                'sandbox_granularity':'task' if self.sandbox_job else None}


class Registry:
    def __init__(self, tools):
        self.tools = {}
        for tool in tools:
            if tool.name in self.tools:
                raise ValueError('Duplicate tool name')
            self.tools[tool.name] = tool

    def get(self, name, agent):
        tool = self.tools.get(name)
        if not tool:
            raise ExecutionError('工具不存在或不属于该 Agent 的权限范围',failure_code='TOOL_UNAVAILABLE')
        if agent not in tool.agents:
            raise ExecutionError('工具不存在或不属于该 Agent 的权限范围',failure_code='PERMISSION_DENIED')
        return tool

    def public(self):
        return [t.public() for t in self.tools.values()]
