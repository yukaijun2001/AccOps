from DrissionPage.errors import NoRectError

from services import page_wait


def test_is_refresh_error_recognizes_drissionpage_localized_no_rect_error():
    assert page_wait.is_refresh_error(NoRectError()) is True
    assert page_wait.is_refresh_error(RuntimeError("该元素没有位置及大小。")) is True
    assert page_wait.is_refresh_error(RuntimeError("This element has no location or size.")) is True
    assert page_wait.is_refresh_error(RuntimeError("Please wait until the page is loaded.")) is True


def test_safe_click_reacquires_element_after_localized_no_rect_error(monkeypatch):
    state = {"first_clicks": 0, "second_clicks": 0}

    class _Element:
        def __init__(self, first: bool):
            self.first = first
            self._loc = ("css selector", '[data-accops-rebind-btn="1"]')

        def click(self):
            if self.first:
                state["first_clicks"] += 1
                raise RuntimeError("该元素没有位置及大小。")
            state["second_clicks"] += 1
            return True

    class _Page:
        def ele(self, selector, timeout=0):
            assert selector == ("css selector", '[data-accops-rebind-btn="1"]')
            return _Element(first=False)

    monkeypatch.setattr(page_wait, "wait_page_stable", lambda page, timeout=5: True)
    monkeypatch.setattr(page_wait, "sleep_active_cancel", lambda seconds: None)

    assert page_wait.safe_click(_Element(first=True), page=_Page(), retries=2) is True
    assert state == {"first_clicks": 1, "second_clicks": 1}
