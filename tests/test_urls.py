from tgvideobot.urls import extract_urls


def test_douyin_messy_share_text():
    t = "5.17 复制打开抖音，看看【某某的作品】这个视频太好笑了 # 搞笑 https://v.douyin.com/iAbCdEf/ Qs:/ 05/12 e@a.Nf"
    assert extract_urls(t) == ["https://v.douyin.com/iAbCdEf/"]


def test_chinese_punctuation_and_dedupe():
    t = "看这个：https://www.youtube.com/watch?v=abc123，真不错。https://youtu.be/xyz! https://youtu.be/xyz"
    assert extract_urls(t) == ["https://www.youtube.com/watch?v=abc123", "https://youtu.be/xyz"]


def test_no_urls():
    assert extract_urls("hello") == []
    assert extract_urls("") == []
