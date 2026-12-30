import pytest

from chunking import MAX_MESSAGE_LENGTH, split_message, strip_at_mention


def test_short_and_boundary_text():
    assert split_message("") == []
    assert split_message("hello") == ["hello"]
    assert split_message("字" * MAX_MESSAGE_LENGTH) == ["字" * MAX_MESSAGE_LENGTH]
    assert len(split_message("字" * (MAX_MESSAGE_LENGTH + 1))) == 2


def test_long_chinese_text_roundtrip():
    text = "这是一段需要分块发送的中文回复。" * 500
    chunks = split_message(text)
    assert len(chunks) > 1
    assert all(0 < len(c) <= MAX_MESSAGE_LENGTH for c in chunks)
    assert "".join(chunks) == text


def test_prefers_newline_boundary():
    text = ("a" * 3000 + "\n") + ("b" * 3000)
    chunks = split_message(text)
    assert chunks == ["a" * 3000 + "\n", "b" * 3000]


def test_unbroken_long_line_hard_split():
    text = "x" * 9500
    chunks = split_message(text)
    assert [len(c) for c in chunks] == [4000, 4000, 1500]
    assert "".join(chunks) == text


def test_custom_max_length_and_invalid():
    assert split_message("abcdef", 2) == ["ab", "cd", "ef"]
    with pytest.raises(ValueError):
        split_message("abc", 0)


def test_strip_at_mention():
    assert strip_at_mention("@Bot 你好") == "你好"
    assert strip_at_mention("  @机器人  hello ") == "hello"
    assert strip_at_mention("hello @Bot") == "hello @Bot"
