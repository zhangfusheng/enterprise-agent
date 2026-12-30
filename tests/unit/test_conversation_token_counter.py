import pytest

from enterprise_agent.application.conversation.token_counter import (
    ConservativeTokenCounter,
    TokenCounter,
)


def test_empty_text_has_no_content_tokens():
    counter = ConservativeTokenCounter()

    assert counter.count_text("") == 0
    assert counter.count_message("") == 4


def test_ascii_text_uses_three_bytes_per_estimated_token():
    counter = ConservativeTokenCounter()

    assert counter.count_text("abc") == 1
    assert counter.count_text("abcd") == 2


def test_common_chinese_text_is_estimated_at_one_token_per_character():
    counter = ConservativeTokenCounter()

    assert counter.count_text("上下文预算") == 5


def test_code_json_and_multibyte_symbols_are_counted_deterministically():
    counter = ConservativeTokenCounter()
    content = '{"状态": true, "icon": "🚀"}'

    first = counter.count_text(content)

    assert first == counter.count_text(content)
    assert first == (len(content.encode("utf-8")) + 2) // 3


def test_long_text_is_counted_without_truncation():
    counter = ConservativeTokenCounter()

    assert counter.count_text("a" * 100_000) == 33_334


def test_message_overhead_is_configurable_and_validated():
    counter = ConservativeTokenCounter(message_overhead=7)

    assert counter.count_message("abc") == 8
    with pytest.raises(ValueError, match="must not be negative"):
        ConservativeTokenCounter(message_overhead=-1)


def test_non_string_input_is_rejected_instead_of_coerced():
    counter = ConservativeTokenCounter()

    with pytest.raises(TypeError, match="must be a string"):
        counter.count_text(None)  # type: ignore[arg-type]


def test_counter_satisfies_the_protocol():
    counter: TokenCounter = ConservativeTokenCounter()

    assert counter.count_message("hello") > counter.count_text("hello")
