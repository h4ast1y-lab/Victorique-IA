"""Itens que um cliente de modelo pode emitir além do texto da resposta."""
from dataclasses import dataclass

@dataclass(frozen=True)
class FinishReason:
    reason: str


@dataclass(frozen=True)
class ReasoningDelta:
    """
    Trecho do raciocínio interno do modelo (ex.: ``reasoning_content`` do
    Qwen 3.5). Nunca faz parte da resposta: não é salvo, não é falado pelo
    TTS e não volta para o modelo nas rodadas seguintes.
    """
    text: str


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int

    @classmethod
    def from_counts(cls, prompt, generated):
        if type(prompt) is int and type(generated) is int and min(prompt, generated) >= 0:
            return cls(prompt, generated)
        return None

    def event(self):
        return {"type": "usage", "input_tokens": self.input_tokens, "output_tokens": self.output_tokens}
