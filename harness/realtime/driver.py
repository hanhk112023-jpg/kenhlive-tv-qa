#!/usr/bin/env python3
"""KenhLive Realtime QA — driver điều hướng (policy xác định, không kịch bản).

Chọn MỘT hành động theo trạng thái hiện tại. Không vision trong policy, trừ
đường thoát kẹt duy nhất (§6 DESIGN.md). Không có action COMPLETE — chỉ gate
mới kết luận mission. Ghi lại rule đã chọn cho mỗi quyết định để replay được.
"""
import hashlib
import re
import unicodedata
from datetime import datetime, timedelta, timezone

MAX_STUCK_LEVELS = 2      # kẹt 2 lần -> FAIL mission
NO_CHANGE_STEPS = 3       # 3 bước không đổi trạng thái = kẹt 1 cấp
# CI-T9 nhóm B mục (3): mission cần trận đang đá được quét tối đa 6 bước
# (bỏ qua thẻ SẮP ĐÁ / cuộn xuống tìm thẻ LIVE) mà không thấy thẻ LIVE
# nào thì kết luận run không có trận đang đá để mở (NO_LIVE_TARGET —
# runner đổi thành UNVERIFIED vì spec có requires_live_row).
_LIVE_SCAN_MAX = 6
# Band nav (y < 140 theo 1080p, CI-T9 mục 3): nhãn nav 'TRỰC TIẾP' không
# phải badge của thẻ trận — không được tính là thẻ LIVE.
_NAV_BAND_Y = 140
# Giờ app hiển thị theo GMT+7 (lịch thi đấu, giờ kickoff).
_GMT7 = timezone(timedelta(hours=7))


def _norm(s):
    """Chuẩn hóa text để so khớp: thường + bỏ dấu tiếng Việt + gộp khoảng
    trắng + bỏ ký tự không phải chữ/số (H13: 'Dung lượng bộ nhớ đệm' vs
    'dung lượng bộ nhớ đệm', 'CHỌN TẬP' vs 'Chọn tập')."""
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = s.replace("đ", "d").replace("Đ", "D").lower()
    s = re.sub(r"[^a-z0-9à-ỹ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _texts_hash(visible_texts):
    blob = "|".join(t for _, t in (visible_texts or [])[:20])
    return hashlib.md5(blob.encode("utf-8", "ignore")).hexdigest()[:10]


class Action:
    def __init__(self, action_type, action_param="", rule="", thought=""):
        self.type = action_type
        self.param = action_param
        self.rule = rule
        self.thought = thought

    def as_dict(self):
        return {"action_type": self.type, "action_param": self.param,
                "rule": self.rule, "thought": self.thought}


class Driver:
    """Policy: directed launch -> tới đích trực tiếp -> khám phá có hướng -> thoát kẹt."""

    def __init__(self, device, gate, mission, vision=None, now_fn=None):
        self.device = device
        self.gate = gate
        self.mission = mission
        self.vision = vision
        # CI-T9 nhóm B mục (3): đồng hồ chích được cho test (trả datetime
        # theo GMT+7). Mặc định: giờ thật theo GMT+7.
        self._now_fn = now_fn
        # Số bước đã đi qua mà chưa thấy thẻ LIVE nào trong mission cần
        # trận đang đá (quét xuống + bỏ qua thẻ SẮP ĐÁ đều tính).
        self._no_live_steps = 0
        self._state_hist = []      # (focused_sig, texts_hash, activity)
        self._stuck_level = 0
        self._vision_assist_used = False
        self._local_unstick_tried = False  # CI-T8 mục 4: kẹt lần 1 thử thoát
        # cục bộ (DPAD_DOWN, ~9s) trước khi tốn vision-assist (~58s/call)
        self._explore_idx = 0
        self._last_action = None
        self._no_change_streak = 0
        self._revisit_streak = 0  # số lần quay lại cùng state trong 6 bước gần nhất (A-B-A-B)
        self._dismiss_tries = 0    # số lần thử đóng dialog chặn trong mission
        self._wrong_dialog_tries = 0  # H13: số lần BACK dialog không phải đích
        # H14 (trial 12 run 43328505259, mission #14 FAIL): đếm số quan
        # sát LIÊN TIẾP đo được video đứng yên (is_playing=False,
        # motion_state False) trong WebPlayerActivity + số lần đã re-fire
        # Play. OK vào WebView lúc embed đang tải/autoplay từng tự pause
        # video ở 00:05 — giờ chỉ re-play khi đo được đứng yên >= 2 quan
        # sát liên tiếp, tối đa 2 lần/mission.
        self._wp_frozen_streak = 0
        self._wp_replay_count = 0
        self._long_press_tried = False  # đã long-press yêu thích 1 lần chưa (CI-T5 mục 10)
        self._keyboard_open_tries = 0  # CI-T9 mục 7: số lần OK mở bàn phím (tối đa 2)
        self._keyboard_typed = False  # CI-T9 mục 7: đã gõ từ khóa khi bàn phím mở chưa
        self._keyboard_submitted = False  # Đã gửi ENTER sau khi gõ từ khóa chưa
        self._seek_idx = 0  # H3: đếm bước quét tìm text mục tiêu (goto_texts)
        self._goto_scroll_idx = 0  # CI-T10: đếm lần fallback cuộn tìm đích dialog
        # Wave 6: đếm số lần SWITCH_TAB liên tiếp tới cùng tab đích mà tab không đổi
        self._switch_tab_target = None
        self._switch_tab_from_tab = None
        self._switch_tab_attempts = 0
        # v6: đảo chiều thoát mép dưới khi bỏ qua thẻ SẮP ĐÁ + đổi trận LIVE
        # khác khi PlayerActivity treo loading >= 3 bước liên tiếp.
        self._skip_upcoming_dir = "DPAD_DOWN"
        self._skip_upcoming_last_sig = None
        self._player_loading_wait_streak = 0
        self._player_retry_other = 0
        self._pending_next_live_step = False
        self._last_opened_live_sig = ""
        # Mission thêm nguồn IPTV bằng UI: pha gõ link / điều hướng / lưu.
        self._iptv_typed = False
        self._iptv_nav1 = False
        self._iptv_nav2 = False
        self._iptv_saved = False
        # Điều hướng sau khi gõ link: có kiểm chứng theo focus thật trong dump.
        self._iptv_kb_closed = False
        self._iptv_last_focus = None
        self._iptv_nav_stall = 0
        self._iptv_post_save_steps = 0
        # Cờ sống qua nhiều bước: nguồn ĐÃ được thêm trong mission này.
        # Không reset khi dialog đóng — nếu không driver quay lại mở dialog
        # thêm nguồn nữa (vòng lặp vô hạn, chạy 47587483019 mission 2 kẹt
        # ở thanh nhóm 14 bước không mở được dialog).
        self._iptv_source_saved = False
        # Số bước dialog THÊM còn mở sau khi đã lưu (dismiss lag ~1 bước):
        # quá 3 bước mà vẫn mở = long-press bị tính thành click (mở nhầm
        # dialog thêm lần nữa) -> BACK đóng để quay về pha săn bằng chứng.
        self._iptv_saved_dialog_steps = 0

    def _state_sig(self, ui_state, activity):
        return (ui_state.get("focused_sig", "NONE"),
                _texts_hash(ui_state.get("all_visible_texts")),
                activity or "?")

    def note_state(self, ui_state, activity, motion_playing=False):
        """Gọi sau mỗi observation: cập nhật streak không đổi trạng thái.
        Video đang phát TRONG PLAYER: UI không đổi là BÌNH THƯỜNG (phim chạy,
        không cần bấm gì) — reset streak về 0, nếu không mission player nào
        cũng FAIL oan vì 'kẹt' dù video đang chạy (bài học CI-T2: WebPlayer
        directed FAIL kẹt cấp 2 ở bước 8 dù video phát). Video đứng yên
        (motion False) thì kẹt vẫn tính như thường. Ngoài player, motion vẫn
        tính kẹt bình thường (hero preview nhỏ không che được UI đổi).
        CI-T5: motion_playing=None = UNKNOWN (watcher đói mẫu, chưa đo được
        — CI-T4 VOD FAIL oan: phim phát thật nhưng motion None cả 9 bước
        trong lúc dump WebPlayer 26.6s). Trong player, UNKNOWN KHÔNG được
        tính vào streak kẹt (không tăng, không reset — chỉ ghi sig vào lịch
        sử); ngoài player None xử như False (hành vi cũ)."""
        act = activity or ""
        is_player = "PlayerActivity" in act or "WebPlayerActivity" in act
        # H14: streak 'video đứng yên' của WebPlayer — chỉ motion_state
        # False (ĐO ĐƯỢC không phát) mới đếm; True (đang phát) hoặc None
        # (UNKNOWN: watcher đói mẫu / màn tải) đều reset — không cho OK
        # re-play trên tín hiệu chưa đo được.
        if "WebPlayerActivity" in act:
            self._wp_frozen_streak = self._wp_frozen_streak + 1 \
                if motion_playing is False else 0
        # CI-T8 mục 6: đang gõ bàn phím = trạng thái ĐANG ĐỔI (phím nhấn,
        # highlight di chuyển) — dump có thể không đổi vì bàn phím in-app
        # mù với uiautomator, nhưng màn hình vẫn đang tương tác. Reset
        # streak kẹt (như video đang phát trong player), nếu không STRESS
        # gõ phím FAIL oan vì "kẹt" (CI-T7). Check cả dump lẫn ảnh.
        if ui_state.get("keyboard_open") or ui_state.get("keyboard_open_image"):
            self._no_change_streak = 0
            self._revisit_streak = 0
            sig = self._state_sig(ui_state, activity)
            self._state_hist.append(sig)
            if len(self._state_hist) > 12:
                self._state_hist.pop(0)
            return
        if motion_playing is None and is_player:
            sig = self._state_sig(ui_state, activity)
            self._state_hist.append(sig)
            if len(self._state_hist) > 12:
                self._state_hist.pop(0)
            return
        if motion_playing and is_player:
            self._no_change_streak = 0
            self._revisit_streak = 0
            sig = self._state_sig(ui_state, activity)
            self._state_hist.append(sig)
            if len(self._state_hist) > 12:
                self._state_hist.pop(0)
            return
        sig = self._state_sig(ui_state, activity)
        if self._state_hist and self._state_hist[-1] == sig:
            self._no_change_streak += 1
        else:
            self._no_change_streak = 0
        # Luân phiên A-B-A-B (CI-T4, reviewer): focused_sig đổi mỗi bước nên
        # streak không tăng, nhưng màn hình không đổi — CI-T3 EPISODE_PICKER
        # nhảy btnHeroBackHome <-> heroPlay qua lại mà không bao giờ bị tính
        # kẹt. Cùng state xuất hiện lại trong 6 state gần nhất (không phải
        # lặp liên tiếp) = 1 lần quay lại; 2 lần quay lại = kẹt (vision-assist
        # hoặc FAIL). Một lần quay lại đơn (VD bấm BACK về chỗ cũ) chưa đủ.
        if sig in self._state_hist[-6:] and (not self._state_hist or self._state_hist[-1] != sig):
            self._revisit_streak += 1
        else:
            self._revisit_streak = 0
        self._state_hist.append(sig)
        if len(self._state_hist) > 12:
            self._state_hist.pop(0)

    def stuck(self):
        return self._no_change_streak >= NO_CHANGE_STEPS or self._revisit_streak >= 2

    def _focused_card_texts(self, ui_state):
        """Text ứng viên của thẻ đang focus (dùng cho _focused_card_status
        và _kickoff_passed_today). Thứ tự: (1) bounds: text của node giao
        nhau / tâm nằm trong bounds focus mở rộng 40px; (2) cửa sổ ±10 node
        quanh node focus, tìm theo id rồi theo focused_text; (3) text của
        chính view đang focus."""
        texts = ui_state.get("all_visible_texts") or []
        if not texts:
            return []
        cands = []
        fb = ui_state.get("focused_bounds")
        nodes = ui_state.get("all_visible_nodes") or []
        if fb and nodes:
            m = re.findall(r"-?\d+", fb)
            if len(m) >= 4:
                fx1, fy1, fx2, fy2 = map(int, m[:4])
                ex1, ey1, ex2, ey2 = fx1 - 40, fy1 - 40, fx2 + 40, fy2 + 40
                for n in nodes:
                    nm = re.findall(r"-?\d+", n.get("bounds") or "")
                    if len(nm) < 4:
                        continue
                    x1, y1, x2, y2 = map(int, nm[:4])
                    cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
                    if (ex1 <= cx <= ex2 and ey1 <= cy <= ey2) or \
                       (x1 < ex2 and x2 > ex1 and y1 < ey2 and y2 > ey1):
                        cands.append((n.get("text") or "").lower())
        if not cands:
            fsig = ui_state.get("focused_sig", "")
            fid = fsig.split("#")[0] if fsig else ""
            idx = next((i for i, (r, _) in enumerate(texts) if r == fid), None) \
                if fid else None
            if idx is None:
                ftxt = (ui_state.get("focused_text") or "").strip().lower()
                if ftxt:
                    idx = next((i for i, (_, t) in enumerate(texts)
                                if (t or "").strip().lower() == ftxt), None)
            if idx is not None:
                lo, hi = max(0, idx - 10), min(len(texts), idx + 11)
                cands = [t.lower() for _, t in texts[lo:hi]]
        _ft = (ui_state.get("focused_text") or "").lower()
        if _ft:
            cands.append(_ft)
        return cands

    def _focused_card_status(self, ui_state):
        """Trạng thái thẻ trận đang focus: 'live' | 'upcoming' | None.
        Ngoài 'sắp đá', nhận diện thêm 'lên sóng lúc', 'sắp diễn ra', badge bị
        cắt '\\bsắp\\b' và thẻ chỉ có giờ kickoff HH:MM (không có 'live'/'trực tiếp')."""
        cands = self._focused_card_texts(ui_state)
        if any(
            ("sắp đá" in t or "sắp diễn ra" in t or "lên sóng lúc" in t or re.search(r"\bsắp\b", t))
            for t in cands
        ):
            return "upcoming"
        if any(re.search(r"\blive\b", t) or "trực tiếp" in t for t in cands):
            return "live"
        return None

    def _now_gmt7(self):
        """Giờ hiện tại theo GMT+7 (giờ app hiển thị)."""
        if self._now_fn is not None:
            return self._now_fn()
        return datetime.now(_GMT7)

    def _kickoff_passed_today(self, ui_state):
        """Trận focus đã bắt đầu theo GIỜ KICKOFF (khi không có badge):
        cửa sổ thẻ có mốc 'Hôm nay' (hoặc ngày DD/MM đúng hôm nay) + một
        giờ kickoff 'HH:MM' đã qua so với giờ hiện tại (GMT+7). CHỈ dùng
        hướng khẳng định, và KHÔNG dùng khi cửa sổ có 'SẮP ĐÁ' (tin badge:
        trận hoãn vẫn chưa đá dù giờ đã qua) hay 'Ngày mai' (giờ ngày mai
        đã qua không có nghĩa là đã đá). Không có mốc ngày thì không kết
        luận (giờ '21:00' không rõ hôm nay hay ngày mai)."""
        cands = self._focused_card_texts(ui_state)
        if any("sắp đá" in t for t in cands):
            return False
        if any("ngày mai" in t for t in cands):
            return False
        now = self._now_gmt7()
        is_today = any("hôm nay" in t for t in cands)
        if not is_today:
            for t in cands:
                dm = re.match(r"^(\d{1,2})/(\d{1,2})$", (t or "").strip())
                if dm and int(dm.group(1)) == now.day \
                        and int(dm.group(2)) == now.month:
                    is_today = True
                    break
        if not is_today:
            return False
        for t in cands:
            tm = re.match(r"^(\d{1,2}):(\d{2})$", (t or "").strip())
            if not tm:
                continue
            hh, mm = int(tm.group(1)), int(tm.group(2))
            if 0 <= hh < 24 and 0 <= mm < 60 \
                    and (hh, mm) <= (now.hour, now.minute):
                return True
        return False

    def _focus_inside_live_card(self, ui_state):
        """Focus đang nằm trong bounds một thẻ chứa badge LIVE/TRỰC TIẾP
        (đường bounds — khi badge không gắn được qua _focused_card_status
        vì id node/khoảng cách). Badge vùng nav (tâm y < 140) không tính:
        nhãn nav 'TRỰC TIẾP' không phải thẻ trận."""
        nodes = ui_state.get("all_visible_nodes") or []
        fb = ui_state.get("focused_bounds")
        if not nodes or not fb:
            return False
        fm = re.findall(r"-?\d+", fb)
        if len(fm) < 4:
            return False
        fcx = (int(fm[0]) + int(fm[2])) // 2
        fcy = (int(fm[1]) + int(fm[3])) // 2
        _card_ids = ("cardroot", "schedcard", "blvcardroot", "livecard", "channelcard")
        for n in nodes:
            t = (n.get("text") or "").lower()
            if not (re.search(r"\blive\b", t) or "trực tiếp" in t):
                continue
            nb = re.findall(r"-?\d+", n.get("bounds") or "")
            if len(nb) < 4:
                continue
            bx, by = (int(nb[0]) + int(nb[2])) // 2, (int(nb[1]) + int(nb[3])) // 2
            if by < _NAV_BAND_Y:
                continue  # badge vùng nav — không phải thẻ trận
            barea = (int(nb[2]) - int(nb[0])) * (int(nb[3]) - int(nb[1]))
            cands = []
            for n2 in nodes:
                nb2 = re.findall(r"-?\d+", n2.get("bounds") or "")
                if len(nb2) < 4:
                    continue
                x1, y1, x2, y2 = map(int, nb2[:4])
                if not (x1 <= bx <= x2 and y1 <= by <= y2):
                    continue
                area = (x2 - x1) * (y2 - y1)
                if area <= barea:
                    continue
                prio = 0 if (n2.get("id") or "").lower() in _card_ids else 1
                cands.append((prio, area, (x1, y1, x2, y2)))
            if not cands:
                continue
            cands.sort()
            card = cands[0][2]
            if card[0] <= fcx <= card[2] and card[1] <= fcy <= card[3]:
                return True
        return False

    def _webplayer_retry_action(self, ui_state):
        """Trang embed/player lỗi tải (net::ERR_CONNECTION_RESET …) hiện nút
        THỬ LẠI (btnWebRetry): phải bấm OK lên nút đó thay vì probe mù —
        trial 10 (run 43227207645) mission #14 FAIL kẹt cấp 2 vì driver chỉ
        DPAD_RIGHT probe, không bao giờ bấm OK lên THỬ LẠI (step_051 kẹt
        ~2 phút QA); cùng URL phát được ở mission #15 nên lỗi nhất thời,
        retry là đủ. Chỉ khớp id chứa 'retry' hoặc text đúng 'thử lại' —
        toast 'Mạng chập chờn – tự thử lại lần N…' KHÔNG được nhận nhầm.
        Trả Action hoặc None khi không thấy nút retry."""
        def _is_retry(nid, txt):
            t = re.sub(r"\s+", " ", (txt or "").strip().lower())
            return "retry" in (nid or "").lower() or t == "thử lại"
        fid = (ui_state.get("focused_sig") or "")
        if fid == "NONE":
            return None  # không có focus nào để OK/goto — để luật khác xử lý
        if _is_retry(fid.split("#")[0], ui_state.get("focused_text")):
            return Action("KEY", "OK", rule="webplayer_retry",
                          thought="Trang player lỗi tải — bấm OK lên THỬ LẠI")
        for n in (ui_state.get("all_visible_nodes") or []):
            if not _is_retry(n.get("id"), n.get("text")):
                continue
            nb = re.findall(r"-?\d+", n.get("bounds") or "")
            if len(nb) < 4:
                continue
            x1, y1, x2, y2 = map(int, nb[:4])
            d = self._direction_to(ui_state, (x1 + x2) // 2, (y1 + y2) // 2)
            if d is None:
                return Action("KEY", "OK", rule="webplayer_retry",
                              thought="Trang player lỗi tải — bấm OK lên THỬ LẠI")
            key, dx, dy = d
            return Action("KEY", key, rule="goto_retry",
                          thought="Đi tới nút THỬ LẠI (%s, lệch %d,%d)"
                                  % (key, dx, dy))
        return None

    def _wp_play_focus_ok(self, ui_state):
        """H14: focus hiện tại có an toàn để bấm OK = toggle play/pause
        không? OK chỉ toggle khi focus ở WebView / nút play-pause của app;
        focus ở nút khác (tốc độ, tua, danh sách tập…) thì OK làm việc
        khác — không được bấm. Nhận diện qua focused_sig/focused_text
        (WebView mù với uiautomator nên thường là 'view'/'Player' toàn
        màn — trial 12 step 55/61)."""
        sig = (ui_state.get("focused_sig") or "").lower()
        txt = (ui_state.get("focused_text") or "").lower()
        if sig == "none":
            return True
        if "playpause" in sig or "webview" in sig or "webplayer" in sig:
            return True
        return "phát" in txt or "tạm dừng" in txt or "player" in txt

    def _needs_live_target(self):
        """Mission chỉ được mở trận ĐANG ĐÁ: mission cần player VÀ spec
        đánh dấu requires_live_row (CI-T9 nhóm B mục (3) — hiện chỉ
        MISSION_PLAYER_STREAMING_AND_CONTROLS; SCHEDULE_LIVE_DIRECTED cũng
        có cờ này nhưng không mở player nên không lọt). IPTV_EPG mở kênh
        (không phải trận) nên không bị chặn."""
        m = self.mission
        return (getattr(m, "requires_live_row", False)
                and m.required_activity == "PlayerActivity"
                and not m.directed_launch)

    def _is_confirmed_live_target(self, ui_state):
        """Focus có chắc chắn là trận ĐANG ĐÁ không (để mở player):
        (a) badge LIVE/TRỰC TIẾP gắn được với thẻ focus; (b) focus nằm
        trong bounds thẻ chứa badge LIVE; (c) giờ kickoff hôm nay đã qua.
        Focus ở nav (nav_*) không bao giờ là thẻ trận — nhãn nav
        'TRỰC TIẾP' từng làm _focused_card_status trả 'live' oan."""
        if (ui_state.get("focused_sig") or "").startswith("nav"):
            return False
        if self._focused_card_status(ui_state) == "live":
            return True
        if self._focus_inside_live_card(ui_state):
            return True
        return self._kickoff_passed_today(ui_state)

    def _goto_live_card_action(self, ui_state):
        """Đi tới thẻ LIVE gần nhất theo id/bounds (CI-T6 mục 6): mission cần
        player mà đang ở list thì tìm thẻ có badge LIVE rồi đi theo hướng tới
        nó, thay vì bấm OK mù trên thẻ đang focus (CI-T5 PLAYER_STREAMING
        lang thang ở list, vision chối 2 lần vì chưa bao giờ vào player).
        Trả Action DPAD theo hướng, hoặc None: không thấy thẻ LIVE, hoặc
        focus đã nằm trong bounds thẻ LIVE (caller bấm OK như thường).
        Thẻ = node nhỏ nhất chứa tâm badge (diện tích lớn hơn badge),
        ưu tiên id thẻ quen thuộc.
        CI-T7 mục 2: CẤM khi dialog/panel đang mở (has_dialog) — luật này
        từng đuổi theo badge LIVE ở list NỀN sau overlay (CI-T6: chạy 4 lần
        nhưng sai trạng thái, dao động dialog↔list) thay vì bấm OK trên
        phòng đang focus. Khi panel đã mở, caller phải bấm OK (open_player)
        trên phòng đang focus, không được đi tìm thẻ khác."""
        if ui_state.get("has_dialog"):
            return None
        if self._is_confirmed_live_target(ui_state):
            return None
        nodes = ui_state.get("all_visible_nodes") or []
        if not nodes:
            return None
        badges = []
        for n in nodes:
            t = (n.get("text") or "").lower()
            if re.search(r"\blive\b", t) or "trực tiếp" in t:
                nb = re.findall(r"-?\d+", n.get("bounds") or "")
                if len(nb) < 4:
                    continue
                # CI-T9 nhóm B mục (3): nhãn nav 'TRỰC TIẾP' (tâm y <
                # 140) không phải badge của thẻ trận — bỏ qua, không đuổi
                # theo nav thay vì đi xuống thẻ LIVE thật.
                if (int(nb[1]) + int(nb[3])) // 2 < _NAV_BAND_Y:
                    continue
                badges.append((n, tuple(map(int, nb[:4]))))
        if not badges:
            return None
        _card_ids = ("cardroot", "schedcard", "blvcardroot", "livecard", "channelcard")
        for _bn, bb in badges:
            bx, by = (bb[0] + bb[2]) // 2, (bb[1] + bb[3]) // 2
            cands = []
            for n in nodes:
                nb = re.findall(r"-?\d+", n.get("bounds") or "")
                if len(nb) < 4:
                    continue
                x1, y1, x2, y2 = map(int, nb[:4])
                if not (x1 <= bx <= x2 and y1 <= by <= y2):
                    continue
                area = (x2 - x1) * (y2 - y1)
                barea = (bb[2] - bb[0]) * (bb[3] - bb[1])
                if area <= barea:
                    continue
                prio = 0 if (n.get("id") or "").lower() in _card_ids else 1
                cands.append((prio, area, (x1, y1, x2, y2)))
            if not cands:
                continue
            cands.sort()
            card = cands[0][2]
            # focus đã nằm trong thẻ LIVE này -> để caller bấm OK
            fb = ui_state.get("focused_bounds")
            if fb:
                fm = re.findall(r"-?\d+", fb)
                if len(fm) >= 4:
                    fcx = (int(fm[0]) + int(fm[2])) // 2
                    fcy = (int(fm[1]) + int(fm[3])) // 2
                    if card[0] <= fcx <= card[2] and card[1] <= fcy <= card[3]:
                        return None
            cx = (card[0] + card[2]) // 2
            cy = (card[1] + card[3]) // 2
            d = self._direction_to(ui_state, cx, cy)
            if d is None:
                return None  # đã kề tâm thẻ -> caller bấm OK
            key, dx, dy = d
            return Action("KEY", key, rule="goto_live_card",
                          thought="Đi tới thẻ LIVE (%s, lệch %d,%d)" % (key, dx, dy))
        return None

    def _direction_to(self, ui_state, tx, ty):
        """Phím D-pad đi từ focus hiện tại tới điểm đích (tx, ty) theo bounds.
        Trả (key, dx, dy) hoặc None khi đã ở ngay trên đích / không có bounds.
        Trục lệch lớn hơn quyết định hướng."""
        fb = ui_state.get("focused_bounds")
        if not fb:
            return None
        m = re.findall(r"-?\d+", fb)
        if len(m) < 4:
            return None
        fx1, fy1, fx2, fy2 = map(int, m[:4])
        fcx, fcy = (fx1 + fx2) // 2, (fy1 + fy2) // 2
        dx, dy = tx - fcx, ty - fcy
        if abs(dx) < 30 and abs(dy) < 30:
            return None  # đã ở ngay trên đích — để luật khác bấm OK
        if abs(dy) >= abs(dx):
            return ("DPAD_DOWN" if dy > 0 else "DPAD_UP", dx, dy)
        return ("DPAD_RIGHT" if dx > 0 else "DPAD_LEFT", dx, dy)

    def _goto_view_action(self, ui_state, view_ids):
        """Đi tới view đích theo id (CI-T5 mục 9): nếu view đã có trong dump
        (all_visible_nodes có bounds) thì đi theo hướng từ focus tới nó, thay
        vì explore mù (CI-T4 EPISODE_PICKER đi lạc về Home trong khi nút đích
        hiện ngay trên màn hình). Trả Action hoặc None (view chưa thấy / đã
        đứng trên view -> caller dùng luật khác)."""
        nodes = {n.get("id"): n for n in (ui_state.get("all_visible_nodes") or [])}
        for vid in view_ids:
            n = nodes.get(vid)
            if not n:
                continue
            nb = re.findall(r"-?\d+", n.get("bounds") or "")
            if len(nb) < 4:
                continue
            x1, y1, x2, y2 = map(int, nb[:4])
            d = self._direction_to(ui_state, (x1 + x2) // 2, (y1 + y2) // 2)
            if d is None:
                return None
            key, dx, dy = d
            return Action("KEY", key, rule="goto_view",
                          thought="Đi tới view đích %s (%s, lệch %d,%d)"
                                  % (vid, key, dx, dy))
        return None

    def _goto_text_action(self, ui_state, texts):
        """Đi tới nút đích theo nhãn text (VD 'CHỌN TẬP'): tìm node có text
        chứa nhãn (không phân biệt hoa/thường) rồi đi theo hướng bounds.
        Trả Action hoặc None (nhãn chưa thấy / đã đứng trên nút)."""
        wants = [_norm(t) for t in (texts or [])]
        wants = [w for w in wants if w]
        if not wants:
            return None
        for n in (ui_state.get("all_visible_nodes") or []):
            txt = _norm(n.get("text"))
            if not any(w in txt for w in wants):
                continue
            nb = re.findall(r"-?\d+", n.get("bounds") or "")
            if len(nb) < 4:
                continue
            x1, y1, x2, y2 = map(int, nb[:4])
            d = self._direction_to(ui_state, (x1 + x2) // 2, (y1 + y2) // 2)
            if d is None:
                return None
            key, dx, dy = d
            return Action("KEY", key, rule="goto_view_text",
                          thought="Đi tới nút '%s' (%s, lệch %d,%d)"
                                  % (n.get("text", "")[:20], key, dx, dy))
        return None

    def _goto_scroll_action(self, m, reason):
        """Hành động cuộn tìm đích dialog khi text đích CHƯA có trong dump.

        CI-T10 (run 48058823045): fallback cũ luôn DPAD_DOWN — đúng khi đích
        ở dưới fold, nhưng NÚT 'CHỌN TẬP' nằm trong HERO (trên cùng danh
        sách). Driver bắt đầu mission ở vị trí mission trước để lại (thường
        sâu trong lưới) và cuộn xuống mãi không bao giờ thấy đích — mission
        #EPISODE_PICKER hết 9 bước với 8 lần DOWN.

        Sửa: vài lần đầu bấm LÊN (về đầu danh sách — hero), vẫn không thấy mới
        quét xuống. Đích ở dưới fold chỉ tốn thêm vài bước đầu.
        """
        self._goto_scroll_idx += 1
        # 3 lần đầu bấm LÊN: hero nằm ở đầu danh sách, driver có thể đang ở
        # sâu trong lưới (vị trí của mission trước để lại) — cần vài nhịp lên
        # mới thấy nút. Vẫn không thấy mới quét xuống.
        if self._goto_scroll_idx <= 3:
            return Action("KEY", "DPAD_UP", rule="goto_target_scroll",
                          thought="%s '%s' — chưa thấy trong dump, cuộn LÊN "
                                  "về hero trước, CẤM OK mù"
                                  % (reason, m.goto_texts[0]))
        return Action("KEY", "DPAD_DOWN", rule="goto_target_scroll",
                      thought="%s '%s' — cuộn xuống tiếp tìm đích, CẤM OK mù"
                              % (reason, m.goto_texts[0]))

    def _focus_on_text(self, ui_state, texts):
        """Focus đang đứng TRÊN hàng/nút mang text đích chưa — nhận diện qua
        text của node CON nằm trong bounds focus (hàng settings là view
        focusable không mang text; text nằm ở TextView con — trial 10
        mission #20: driver đã tới đúng hàng 'Liên hệ & Báo lỗi' — focus
        view [0,810][1920,972] — nhưng luật open_dialog chỉ nhìn
        focused_view.text nên không nhận ra và không bấm OK lần nào, mission
        FAIL 8 bước). Tâm node text phải nằm trong bounds focus mở rộng
        40px (cùng cách _focused_card_texts gắn badge với thẻ)."""
        wants = [_norm(t) for t in (texts or [])]
        wants = [w for w in wants if w]
        fb = ui_state.get("focused_bounds")
        if not wants or not fb:
            return False
        m = re.findall(r"-?\d+", fb)
        if len(m) < 4:
            return False
        fx1, fy1, fx2, fy2 = map(int, m[:4])
        ex1, ey1, ex2, ey2 = fx1 - 40, fy1 - 40, fx2 + 40, fy2 + 40
        for n in (ui_state.get("all_visible_nodes") or []):
            txt = _norm(n.get("text"))
            if not any(w in txt for w in wants):
                continue
            nm = re.findall(r"-?\d+", n.get("bounds") or "")
            if len(nm) < 4:
                continue
            x1, y1, x2, y2 = map(int, nm[:4])
            cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
            if ex1 <= cx <= ex2 and ey1 <= cy <= ey2:
                return True
        return False

    def _on_episode_chip(self, ui_state):
        """Focus đang ở chip tập 'Tập N' của dialog chọn tập (id
        tvEpisodeName hoặc text 'Tập <số>') — OK ở đây là CHỌN TẬP mở
        player, hành vi ĐÚNG của mission, không phải 'mở dialog đích' mù.
        Chip chỉ tồn tại BÊN TRONG dialog chọn tập nên dialog đích chắc
        chắn đã mở — kể cả khi dump trượt has_dialog (trial 5 step_051:
        footer ngoài màn hình). Miễn luật H13 goto-strict; KHÔNG áp cho
        nút action của dialog (nút đỏ storage không phải chip tập)."""
        if (ui_state.get("focused_sig") or "").startswith("tvEpisodeName"):
            return True
        return bool(re.match(r"(?i)^tập\s*\d+",
                             (ui_state.get("focused_text") or "").strip()))

    def _dismiss_dialog_action(self, ui_state):
        """Trả Action đóng dialog chặn, hoặc None nếu không phải dialog chặn.
        Dialog chào mừng 'THÔNG BÁO' lần đầu (btnCloseFeedback) chặn MỌI
        mission — phải đóng trước, kể cả mission cần dialog (nó không phải
        dialog đích, và gate sẽ tính pass giả nếu để nó mở — bài học CI-T1:
        harness cũ bấm OK trên btnCloseFeedback ở bước 1, driver mới không
        có luật này nên 16/17 mission kẹt)."""
        if not ui_state.get("has_dialog"):
            self._dismiss_tries = 0
            self._wrong_dialog_tries = 0
            return None
        dialog_ids = ui_state.get("dialog_ids") or []
        is_welcome = "btnCloseFeedback" in dialog_ids
        if not is_welcome and self.mission.needs_dialog:
            return None  # có thể là dialog đích — để nguyên
        # CI-T7 mục 2: panel chi tiết trận (MatchDetailPanel) KHÔNG phải
        # dialog chặn khi mission cần player — nó là ĐƯỜNG VÀO player: OK
        # trên phòng đang focus mở thẳng player (onPlayRoom). Đóng nó bằng
        # BACK rồi đuổi badge LIVE ở list nền là đúng lỗi A-B-A-B của CI-T6
        # (rule 0c2 chạy 4 lần sai trạng thái). Để nguyên cho luật 0c bấm OK.
        _is_panel = any((d or "").startswith("panel") or d == "blvCardRoot"
                        for d in dialog_ids)
        if _is_panel and self.mission.required_activity in (
                "PlayerActivity", "WebPlayerActivity"):
            return None
        if self._dismiss_tries >= 3:
            return Action("FAIL", "", rule="dialog:blocked",
                          thought="Dialog chặn vẫn mở sau 3 lần đóng thử")
        self._dismiss_tries += 1
        focused_text = (ui_state.get("focused_text") or "").lower()
        focused_sig = ui_state.get("focused_sig", "")
        if any(k in focused_text for k in ("đã hiểu", "đóng", "ok", "bỏ qua", "hủy")) \
                or "close" in focused_sig.lower():
            return Action("KEY", "OK", rule="dismiss_dialog_ok",
                          thought="Đóng dialog chặn bằng OK trên '%s'" % focused_text[:30])
        return Action("KEY", "BACK", rule="dismiss_dialog_back",
                      thought="Đóng dialog chặn bằng BACK")

    def _iptv_add_source_action(self, ui_state, activity):
        """Luồng thật: mở tab -> bấm nút thêm -> gõ link -> lưu.
        Không seed SharedPreferences; AI thao tác đúng như người dùng."""
        m = self.mission
        if not m.input_text:
            return None
        blob = _norm(" ".join(t for _, t in (ui_state.get("all_visible_texts") or [])))
        # Đã thấy kênh thật của nguồn vừa thêm -> gate tự chấm, driver thôi thao tác.
        if not ui_state.get("has_dialog"):
            for t in (m.required_texts or []):
                if t and _norm(t) in blob:
                    return None
        act = activity or ""
        if "PlayerActivity" in act:
            return Action("KEY", "BACK", rule="iptv_add:leave_player",
                          thought="Đang trong player — BACK về lưới để thêm nguồn")
        nodes = {n.get("id"): n for n in (ui_state.get("all_visible_nodes") or [])}
        # AlertDialog thêm nguồn có thể không được device.py gắn has_dialog;
        # nhận diện bằng chính ô link trong dialog.
        dialog_open = bool(ui_state.get("has_dialog")) or ("addChannelUrl" in nodes)
        if self._iptv_source_saved and dialog_open and "addChannelUrl" in nodes:
            # Dialog THÊM còn mở sau khi đã bấm lưu: app có thể đang dò playlist
            # (nút Thêm disable, 'Đang kiểm tra…'). Phải WAIT, không được để rule
            # dismiss chung BACK đóng dialog giữa chừng (chạy 47829797967:
            # BACK huỷ ngang lúc đang lưu). Quá 6 bước vẫn mở = dialog kẹt thật.
            blob_now = _norm(" ".join(t for _, t in (ui_state.get("all_visible_texts") or [])))
            saving = ("dang kiem tra" in blob_now) or ("dang tai" in blob_now)
            self._iptv_saved_dialog_steps += 1
            if self._iptv_saved_dialog_steps >= (12 if saving else 3):
                self._iptv_saved_dialog_steps = 0
                return Action("KEY", "BACK", rule="iptv_add:close_add_dialog",
                              thought="Đóng dialog thêm nguồn thừa — nguồn đã lưu, mở quản lý nguồn để xác nhận")
            return Action("WAIT", "2.0", rule="iptv_add:wait_save",
                          thought="Chờ app dò playlist và tự đóng dialog sau khi lưu")
        if self._iptv_source_saved and not dialog_open:
            self._iptv_saved_dialog_steps = 0
            # ĐÃ thêm nguồn xong (dialog đã đóng sau khi lưu): nhiệm vụ còn lại
            # là lộ bằng chứng trong UI dump.
            want = _norm(" ".join(m.required_texts or []))
            focused = (ui_state.get("focused_sig") or "NONE").split("#")[0]
            if "quan ly nguon" in want:
                # Nguồn mới vào store ngay khi dialog đóng nhưng nạp kênh chạy
                # async; mở drawer quá sớm thấy thiếu (N-1) rồi bị dismiss đóng.
                self._iptv_post_save_steps += 1
                if self._iptv_post_save_steps <= 2:
                    return Action("WAIT", "2.0", rule="iptv_add:wait_after_save",
                                  thought="Chờ nguồn mới vào store trước khi mở quản lý nguồn")
                # Bằng chứng nằm trong drawer QUẢN LÝ NGUỒN (tiêu đề
                # 'Quản lý nguồn IPTV (N)'): mở bằng nút "Nguồn" (click thường).
                # Long-press nút "+" không đáng tin trên TV box (đã chạy
                # 47816356269: 6 lần long-press không mở được drawer).
                manage = nodes.get("btnIptvManageSources")
                if manage:
                    b = manage.get("bounds") or ""
                    mm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
                    if mm:
                        x1, y1, x2, y2 = map(int, mm.groups())
                        return Action("TAP", "%d,%d" % ((x1 + x2) // 2, (y1 + y2) // 2),
                                      rule="iptv_add:open_manage_sources",
                                      thought="Mở quản lý nguồn bằng nút Nguồn để lộ bằng chứng")
            # Bằng chứng là NHÓM KÊNH trên thanh nhóm ngang: cuộn tới khi thấy.
            if focused == "groupTitle":
                return Action("KEY", "DPAD_RIGHT", rule="iptv_add:scroll_groups",
                              thought="Cuộn thanh nhóm sang phải tìm nhóm của nguồn mới")
            a = self._goto_view_action(ui_state, ["groupTitle"])
            if a:
                return a
            if focused == "btnIptvAddCustom":
                return Action("KEY", "DPAD_LEFT", rule="iptv_add:scroll_groups",
                              thought="Rời nút + về thanh nhóm để tìm nhóm của nguồn mới")
            return Action("KEY", "DPAD_UP", rule="iptv_add:scroll_groups",
                          thought="Lên thanh nhóm để tìm nhóm của nguồn mới")
        if not dialog_open:
            self._iptv_typed = self._iptv_nav1 = self._iptv_nav2 = self._iptv_saved = False
            self._iptv_kb_closed = False
            self._iptv_last_focus = None
            self._iptv_nav_stall = 0
            self._iptv_post_save_steps = 0
            focused = (ui_state.get("focused_sig") or "NONE").split("#")[0]
            if focused == "btnIptvAddCustom":
                return Action("KEY", "OK", rule="iptv_add:open_dialog",
                              thought="Bấm nút thêm nguồn để mở dialog dán link")
            # Thanh nhóm kênh nằm NGANG trong cùng hàng với nút "+": DPAD_RIGHT
            # chỉ cuộn danh sách nhóm, không bao giờ sang nút (chạy 47587483019:
            # driver cuộn hết nhóm rồi hết bước). Bấm thẳng theo toạ độ.
            add = nodes.get("btnIptvAddCustom")
            if add:
                b = add.get("bounds") or ""
                mm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
                if mm:
                    x1, y1, x2, y2 = map(int, mm.groups())
                    return Action("TAP", "%d,%d" % ((x1 + x2) // 2, (y1 + y2) // 2),
                                  rule="iptv_add:tap_add_button",
                                  thought="Bấm nút + (nhóm kênh chiếm hàng ngang, D-pad không sang được)")
            a = self._goto_view_action(ui_state, ["btnIptvAddCustom"])
            if a:
                return a
            return Action("KEY", "DPAD_UP", rule="iptv_add:seek_button",
                          thought="Tìm nút thêm nguồn trên header Truyền hình")
        # Dialog đang mở: chỉ xử lý nếu đúng dialog thêm nguồn.
        if "addChannelUrl" not in nodes:
            return None
        focused = (ui_state.get("focused_sig") or "NONE").split("#")[0]
        if not self._iptv_typed:
            if focused != "addChannelUrl":
                a = self._goto_view_action(ui_state, ["addChannelUrl"])
                if a:
                    return a
                return Action("KEY", "DPAD_DOWN", rule="iptv_add:seek_url",
                              thought="Đi xuống ô link trong dialog")
            self._iptv_typed = True
            return Action("TEXT_RAW", m.input_text, rule="iptv_add:type_link",
                          thought="Gõ link playlist vào ô link")
        # Sau khi gõ link: điều hướng CÓ KIỂM CHỨNG theo focused_sig thật.
        # IME giữ D-pad ở ô link (đã chạy 47816356269: 2 lần DPAD_DOWN không
        # đổi focus), nên khi kẹt thì dùng TAB (không bị IME nuốt) thay vì
        # tap toạ độ (tap trúng bàn phím ảo).
        if not self._iptv_saved:
            try:
                ime_open = bool(self.device.is_ime_shown())
            except Exception:
                ime_open = False
            if ime_open and not self._iptv_kb_closed:
                self._iptv_kb_closed = True
                return Action("KEY", "BACK", rule="iptv_add:close_ime",
                              thought="Đóng bàn phím ảo trước khi điều hướng xuống nút Thêm")
            ftext = (ui_state.get("focused_text") or "").strip().lower()
            if focused in ("addChannelUrl", "addChannelName"):
                if focused == self._iptv_last_focus:
                    self._iptv_nav_stall += 1
                else:
                    self._iptv_nav_stall = 0
                self._iptv_last_focus = focused
                if self._iptv_nav_stall >= 2:
                    return Action("KEY", "TAB", rule="iptv_add:tab_fallback",
                                  thought="D-pad bị IME nuốt — TAB để thoát khỏi ô nhập")
                return Action("KEY", "DPAD_DOWN", rule="iptv_add:nav_down",
                              thought="Xuống nấc tiếp theo: ô link → ô tên → nút Thêm")
            # Focus không còn ở ô nhập: chỉ bấm OK khi đúng nút của dialog.
            is_button = focused in ("button1", "button2", "android:id/button1", "android:id/button2") \
                or ftext in ("thêm", "them", "huỷ", "huy", "hủy", "cancel")
            if is_button:
                self._iptv_saved = True
                self._iptv_source_saved = True
                return Action("KEY", "OK", rule="iptv_add:save",
                              thought="Bấm Thêm để lưu nguồn và chờ tải kênh")
            return Action("KEY", "TAB", rule="iptv_add:tab_to_button",
                          thought="Focus chưa ở nút Thêm — TAB để tìm nút")

    def next_action(self, ui_state, activity, frame_png, t_offset):
        """Trả Action hoặc ('FAIL', reason) khi driver quyết định dừng mission."""
        m, gate = self.mission, self.gate
        focused_sig = ui_state.get("focused_sig", "NONE")
        focused_text = (ui_state.get("focused_text") or "").lower()
        act = activity or ""

        # -- 0. Mission thêm nguồn IPTV: AI tự mở dialog, gõ link, lưu.
        if m.name.startswith("MISSION_IPTV_ADD_SOURCE"):
            iptv_action = self._iptv_add_source_action(ui_state, act)
            if iptv_action is not None:
                return iptv_action

        # -- 0. Dialog chặn: đóng trước mọi thứ (kể cả trước luật kẹt).
        dismiss = self._dismiss_dialog_action(ui_state)
        if dismiss is not None:
            return dismiss

        # -- 0a. H13: dialog đang mở nhưng KHÔNG phải dialog đích — mission có
        # goto_texts + required_texts chỉ tồn tại BÊN TRONG dialog đích (VD
        # 'xóa toàn bộ bộ nhớ đệm' chỉ có trên nút Positive của storage
        # dialog, không có trong danh sách Cài đặt). Trial 12 (run
        # 43328505259) mission #20: OK mù mở nhầm dialog 'Chất lượng hình',
        # driver explore mù trong dialog đó tới hết bước. Nếu blob text của
        # dump không chứa required_text nào -> dialog này là nhầm -> BACK
        # đóng (tối đa 3 lần), observation sau has_dialog=False nên luật
        # 1b tự quay lại goto từ focus hiện tại. An toàn: mission không có
        # goto_texts/required_texts không bị ảnh hưởng; feedback dialog
        # ('nhóm telegram' có sẵn trong list nền) và episode picker ('tập'
        # có khắp dump) không bao giờ kích hoạt guard này.
        if m.needs_dialog and m.goto_texts and m.required_texts \
                and ui_state.get("has_dialog") \
                and self._wrong_dialog_tries < 3:
            _blob_n = _norm(" ".join(t for _, t in
                                    ui_state.get("all_visible_texts", [])))
            if not any(_norm(t) in _blob_n for t in m.required_texts):
                self._wrong_dialog_tries += 1
                return Action("KEY", "BACK", rule="wrong_dialog_back",
                              thought="Dialog đang mở thiếu text đích '%s' — "
                                      "không phải dialog cần mở, BACK đóng "
                                      "rồi quay lại goto (lần %d/3)"
                                      % (m.required_texts[0], self._wrong_dialog_tries))

        # -- 0b. Kẹt: thoát cục bộ lần 1, vision lần 2, FAIL lần 3.
        if self.stuck():
            # CI-T8 mục 4 (tốc độ): vision latency trung bình 57,9s/call là
            # nút thắt (11 call = 637,2s) — kẹt lần 1 thử thoát CỤC BỘ
            # (DPAD_DOWN, ~9s) trước; chỉ tốn vision khi vẫn kẹt sau đó.
            # Kẹt thật (A-B-A-B / đứng yên thật) thì vision vẫn chạy ở lần 2.
            if not self._local_unstick_tried:
                self._local_unstick_tried = True
                self._no_change_streak = 0
                self._revisit_streak = 0
                _hist_last = str(self.device.action_history[-1]) if getattr(self.device, "action_history", None) else ""
                _unstick_key = "DPAD_UP" if (self._last_action == "KEY DPAD_DOWN" or "DPAD_DOWN" in _hist_last) else "DPAD_DOWN"
                return Action("KEY", _unstick_key, rule="stuck:local_unstick",
                              thought="Kẹt lần 1: thử %s cục bộ trước khi tốn vision" % _unstick_key)
            if not self._vision_assist_used and self.vision is not None and self.vision.available() \
                    and self.vision.remaining() > 0 and frame_png:
                self._vision_assist_used = True
                self._stuck_level = 1
                tried = ", ".join(self.device.action_history[-4:]) or "chưa bấm gì"
                _ctx = {
                    "mission": m.name,
                    "activity": act,
                    "focused_sig": focused_sig,
                    "focused_text": focused_text,
                    "has_dialog": bool(ui_state.get("has_dialog")),
                    "dialog_ids": ui_state.get("dialog_ids") or [],
                    "loading_screen": bool(ui_state.get("loading_screen")),
                    "visible_texts": [t for _, t in (ui_state.get("all_visible_texts") or [])[:15]],
                }
                res, err = self.vision.stuck_assist(frame_png, m.target_desc, tried, context=_ctx)
                if res and res.get("action") in ("KEY", "SWITCH_TAB", "BACK") and res.get("param"):
                    self._no_change_streak = 0
                    return Action(res["action"], res["param"], rule="stuck:vision_assist",
                                  thought="Kẹt, vision gợi ý %s %s" % (res["action"], res["param"]))
            self._stuck_level = 2
            if self._revisit_streak >= 2:
                thought = "Kẹt cấp 2: luân phiên qua lại cùng trạng thái (A-B-A-B), màn hình không tiến triển"
            else:
                thought = "Kẹt cấp 2: %d bước liên tiếp không đổi trạng thái" % NO_CHANGE_STEPS
            return Action("FAIL", "", rule="stuck:level2", thought=thought)

        # -- 0b. Sai tab: mission khai tab đích mà đang ở tab khác -> chuyển tab.
        # (Runner đã reset tab đầu mission; luật này là lưới an toàn khi BACK
        # hoặc điều hướng làm lạc tab giữa chừng.)
        # H4: CẤM khi đang trong player (PlayerActivity/WebPlayerActivity) —
        # SWITCH_TAB chạy `am start MainActivity` nên GIẾT player đang phát.
        # Trial 5 (run 43183031119): IPTV đang phát thật (motion 10.37) mà
        # luật này nổ vì dump player chứa nút OSD 'VỀ TRỰC TIẾP' (detect_tab
        # trả 0 ≠ tab 2) -> SWITCH_TAB 2 -> player thoát về lưới -> vision
        # chạy trên khung lưới/khung tải luồng, deny oan 2 lần. Trong player
        # thì tab không còn ý nghĩa (player mới là đích), ra khỏi player rồi
        # luật này mới được chạy lại.
        # Wave 6: bộ đếm thất bại đổi tab — nếu sau 2 lần SWITCH_TAB liên tiếp
        # tới cùng tab đích mà tab không đổi thì dừng mission nhanh thay vì lặp 8-14 lần.
        if m.tab is not None and "PlayerActivity" not in act \
                and "WebPlayerActivity" not in act:
            cur_tab = self.device.detect_tab_index(ui_state)
            if cur_tab is not None:
                if cur_tab == m.tab:
                    self._switch_tab_target = None
                    self._switch_tab_from_tab = None
                    self._switch_tab_attempts = 0
                else:
                    if self._switch_tab_target == m.tab and self._switch_tab_from_tab is not None:
                        if cur_tab != self._switch_tab_from_tab:
                            self._switch_tab_attempts = 0
                            self._switch_tab_from_tab = cur_tab
                    else:
                        self._switch_tab_target = m.tab
                        self._switch_tab_from_tab = cur_tab
                        self._switch_tab_attempts = 0

                    if self._switch_tab_attempts >= 2:
                        return Action("FAIL", "", rule="goto_tab",
                                      thought="Không chuyển được sang tab %s" % m.tab)

                    self._switch_tab_attempts += 1
                    return Action("SWITCH_TAB", str(m.tab), rule="goto_tab",
                                  thought="Đang ở tab %s, mission cần tab %s" % (cur_tab, m.tab))

        # -- 0b2. Chống kẹt Gboard TV (gõ qqqq...) + mission cần bàn phím thật.
        _kb_open_now = bool(ui_state.get("keyboard_open")
                            or ui_state.get("keyboard_open_image"))
        _ft_clean = (focused_text or "").strip()
        if "PlayerActivity" not in act and "WebPlayerActivity" not in act:
            # Nếu lỡ nhập lặp 1 ký tự >= 3 lần (vd Gboard TV spam 'qqqqq...') -> đóng bàn phím ngay.
            if len(_ft_clean) >= 3 and len(set(_ft_clean)) == 1 and _ft_clean.isalpha():
                return Action("KEY", "BACK", rule="keyboard:anti_repeat",
                              thought="Phát hiện lặp ký tự '%s' từ bàn phím ảo — BACK đóng bàn phím" % _ft_clean[:12])
            # Bàn phím bật lạc trong mission KHÔNG cần bàn phím -> đóng ngay, cấm bấm OK spam 'q'.
            if _kb_open_now and not m.needs_keyboard:
                return Action("KEY", "BACK", rule="keyboard:dismiss_stray",
                              thought="Bàn phím đang mở ngoài mission tìm kiếm — BACK đóng bàn phím")

        if m.needs_keyboard and "PlayerActivity" not in act \
                and "WebPlayerActivity" not in act:
            _fid = (focused_sig.split("#")[0] or "").lower()
            _on_search_box = ("search" in _fid or "tìm" in focused_text or "nhập" in focused_text or "edt" in _fid)
            if _kb_open_now:
                if not self._keyboard_typed:
                    self._keyboard_typed = True
                    return Action("TEXT", "uefa", rule="keyboard:type",
                                  thought="Bàn phím đã mở — gõ từ khóa 'uefa' qua adb input")
                if not self._keyboard_submitted:
                    self._keyboard_submitted = True
                    return Action("KEY", "ENTER", rule="keyboard:submit",
                                  thought="Đã gõ từ khóa — nhấn ENTER gửi tìm kiếm và ẩn bàn phím")
            elif self._keyboard_open_tries < 2:
                if _on_search_box:
                    self._keyboard_open_tries += 1
                    return Action("KEY", "OK", rule="keyboard:open",
                                  thought="Bấm OK trên ô tìm kiếm để mở bàn phím thật")
                _goto_kb = self._goto_view_action(
                    ui_state, ["searchInput", "searchPhimInput", "searchChannelInput",
                               "edtSearch", "etSearch", "etSearchQuery", "searchEdit"])
                if _goto_kb is not None:
                    _goto_kb.rule = "keyboard:goto_input"
                    return _goto_kb
            elif _on_search_box and not self._keyboard_typed:
                self._keyboard_typed = True
                return Action("TEXT", "uefa", rule="keyboard:type_fallback",
                              thought="Ô tìm kiếm đang focus — gõ trực tiếp 'uefa' để tránh đứng yên")

        # -- 0d. Thẻ đang focus là trận CHƯA ĐÁ thì không mở player/dialog từ
        # nó: tìm thẻ LIVE khác (CI-T5 mục 3). CI-T6 mục 5: mở rộng sang MỌI
        # mission (trước đây chỉ mission sẽ bấm OK mở player/dialog) — trận
        # INTERF 19:00 ở ROOM_PICKER step_013/014 CI-T5 đã vào player loading
        # vô hạn + tiêu đề 'null · VIE - CHI' vì thẻ [SẮP ĐÁ] không bị chặn
        # khi mission không thuộc nhóm cũ.
        if "PlayerActivity" not in act and "WebPlayerActivity" not in act \
                and not ui_state.get("has_dialog"):
            if self._focused_card_status(ui_state) == "upcoming":
                # CI-T9 nhóm B mục (3): mission cần trận đang đá mà bỏ qua
                # quá nhiều thẻ SẮP ĐÁ liên tiếp không gặp thẻ LIVE nào thì
                # kết luận run không có trận đang đá để mở (NO_LIVE_TARGET),
                # thay vì đốt hết 8 bước rồi FAIL oan.
                if self._needs_live_target():
                    self._no_live_steps += 1
                    if self._no_live_steps > _LIVE_SCAN_MAX:
                        return Action("FAIL", "", rule="no_live_target",
                                      thought="Bỏ qua %d thẻ [SẮP ĐÁ] liên tiếp mà "
                                              "không gặp thẻ LIVE nào — run không có "
                                              "trận đang đá để mở, chưa kiểm được "
                                              "(UNVERIFIED)" % _LIVE_SCAN_MAX)
                if (self._skip_upcoming_last_sig is not None
                        and self._skip_upcoming_last_sig == focused_sig):
                    self._skip_upcoming_dir = (
                        "DPAD_UP" if self._skip_upcoming_dir == "DPAD_DOWN"
                        else "DPAD_DOWN"
                    )
                self._skip_upcoming_last_sig = focused_sig
                return Action("KEY", self._skip_upcoming_dir, rule="skip_upcoming_card",
                              thought="Thẻ đang focus là trận [SẮP ĐÁ] (chưa đá) — "
                                      "bỏ qua (%s), tìm thẻ LIVE để mở"
                                      % self._skip_upcoming_dir)
            self._skip_upcoming_last_sig = None

        # -- 0c1. Sau khi BACK khỏi một luồng thể thao treo tải, chuyển sang
        # thẻ LIVE kế tiếp thay vì mở lại chính trận/hero vừa treo.
        if self._pending_next_live_step \
                and "PlayerActivity" not in act \
                and "WebPlayerActivity" not in act \
                and not ui_state.get("has_dialog"):
            self._pending_next_live_step = False
            _ref_sig = focused_sig if (focused_sig and focused_sig != "NONE") else self._last_opened_live_sig
            _next_key = "DPAD_DOWN" if ("hero" in _ref_sig.lower() or focused_sig == "NONE") else "DPAD_RIGHT"
            return Action("KEY", _next_key, rule="select_next_live_match",
                          thought="Chuyển sang trận LIVE khác sau khi luồng trước treo tải")

        # -- 0c2. Mission cần player mà đang ở list: đi tới thẻ LIVE rồi mới
        # bấm OK (CI-T6 mục 6; như goto-view-by-id của EPISODE_PICKER).
        # CI-T7 mục 2: gate bằng `not has_dialog` — dialog/panel đang mở
        # (VD MatchDetailPanel đã mở, focus trên blvCardRoot) thì KHÔNG đuổi
        # theo badge LIVE ở list nền sau overlay; rơi xuống luật 0c bấm OK
        # trên phòng đang focus (đường open_player hiện có).
        if (m.required_activity in ("PlayerActivity", "WebPlayerActivity")
                or m.needs_dialog) \
                and not m.directed_launch \
                and not m.goto_texts \
                and "PlayerActivity" not in act \
                and "WebPlayerActivity" not in act \
                and not ui_state.get("has_dialog"):
            goto_live = self._goto_live_card_action(ui_state)
            if goto_live is not None:
                return goto_live

        # -- 0c3. Mission cần trận đang đá mà goto_live không tìm thấy thẻ
        # LIVE nào trong dump (không có badge LIVE, hoặc focus đã đứng trên
        # thẻ LIVE — trường hợp sau đã được xác nhận ở dưới): TUYỆT ĐỐI
        # không bấm OK mù trên focus chưa xác nhận (CI-T9 Thử 3: step_016/
        # 018 bấm OK trên focus không text '' sau khi player thoát, mở nhầm
        # KUW–SYR đá ngày mai). Cuộn xuống tìm thẻ LIVE; quét hết lượt mà
        # không thấy thì FAIL NO_LIVE_TARGET — runner đổi thành UNVERIFIED
        # khi run không có hàng LIVE nào (spec requires_live_row). Panel đã
        # mở (has_dialog) thì không áp: trận đã được chọn lúc mở panel, OK
        # trên phòng đang focus là đường vào player (luật 0c như cũ).
        if self._needs_live_target() \
                and "PlayerActivity" not in act \
                and "WebPlayerActivity" not in act \
                and not ui_state.get("has_dialog"):
            if not self._is_confirmed_live_target(ui_state):
                self._no_live_steps += 1
                if self._no_live_steps > _LIVE_SCAN_MAX:
                    return Action("FAIL", "", rule="no_live_target",
                                  thought="Không thấy thẻ trận LIVE/TRỰC TIẾP nào "
                                          "sau %d bước quét — run không có trận "
                                          "đang đá để mở, chưa kiểm được "
                                          "(UNVERIFIED)" % _LIVE_SCAN_MAX)
                return Action("KEY", "DPAD_DOWN", rule="scan_live_card",
                              thought="Chưa thấy thẻ LIVE — cuộn xuống tìm trận "
                                      "đang đá, không mở trận chưa xác nhận")

        # -- 0c. Mission cần player mà đang ở màn chính -> bấm OK mở player.
        # (Không áp dụng mission directed_launch — launch đã mở sẵn player.)
        # CI-T9 nhóm B mục (3): mission cần trận đang đá chỉ tới đây khi
        # focus ĐÃ xác nhận là trận đang đá (luật 0c3 chặn mọi trường hợp
        # khác) — OK mù trên focus '' / thẻ chưa xác nhận đã bị loại.
        if m.required_activity in ("PlayerActivity", "WebPlayerActivity") \
                and not m.directed_launch \
                and "PlayerActivity" not in act and "WebPlayerActivity" not in act:
            if focused_sig != "NONE":
                # Focus ở dải trên (app bar / hàng chip lọc, y < 200) thì OK
                # chỉ chọn lại bộ lọc, KHÔNG mở player — run 48237068339 đốt
                # 6 bước OK lên chip 'Tất cả' rồi hết bước, mission FAIL oan.
                _mb = re.search(r"\[(\d+),(\d+)\]", focused_sig)
                if _mb and int(_mb.group(2)) < 200:
                    return Action("KEY", "DPAD_DOWN", rule="skip_top_band_player",
                                  thought="Focus ở dải trên ('%s') — OK không mở "
                                          "player; xuống vùng nội dung trước"
                                          % (focused_text or "")[:24])
                self._last_opened_live_sig = focused_sig
                return Action("KEY", "OK", rule="open_player",
                              thought="Mở player từ '%s'" % focused_text[:30])

        # -- 1b. Mission có nút đích mở dialog (VD 'CHỌN TẬP'): đi tới đúng
        # nút đó trước khi bấm OK (CI-T5 mục 9). Focus chưa đứng trên nút thì
        # đi theo hướng bounds; đã đứng trên nút (goto trả None) thì rơi
        # xuống luật 1 bấm OK như thường.
        if m.needs_dialog and not ui_state.get("has_dialog") and m.goto_texts:
            # H13 (trial 12 run 43328505259, mission #20 FAIL lần 3):
            # driver bấm OK mù 4 lần — 3 lần trên tab nav 'CÀI ĐẶT'
            # (focused_text='') và 1 lần mở nhầm dialog 'Chất lượng hình' —
            # vì goto_text_action trả None khi hàng đích nằm dưới fold
            # (node bị lọc khỏi dump) nên luật rơi xuống open_dialog OK
            # bất kể focus đang ở đâu. Giờ: CHỈ được OK khi _focus_on_text
            # xác nhận hàng đang focus mang text đích (chuẩn hóa thường +
            # bỏ dấu); mọi trường hợp khác đều điều hướng — goto theo
            # bounds nếu thấy node đích, không thì CUộn DOWN tiếp (không
            # OK mù, không explore mù — explore có thể lạc sang hàng khác
            # rồi OK nhầm như trial 12). Hết max_steps vẫn FAIL trung
            # thực — không nới budget, không bịa OK.
            if not self._focus_on_text(ui_state, m.goto_texts) \
                    and not self._on_episode_chip(ui_state):
                goto = self._goto_text_action(ui_state, m.goto_texts)
                if goto is not None:
                    return goto
                return self._goto_scroll_action(
                    m, "Chưa xác nhận focus trên hàng đích")

        # -- 1c. Mission cần long-press yêu thích (CI-T5 mục 10, nợ cũ):
        # IPTV favorites chưa từng kiểm tra thật vì driver không bao giờ phát
        # LONG_PRESS (execute đã có sẵn từ đầu nhưng không rule nào dùng).
        # Long-press OK 1 lần/mission trên thẻ đang focus (không phải nav),
        # rồi để gate/driver tiếp tục như thường.
        if m.needs_long_press and not self._long_press_tried:
            if focused_sig != "NONE" and not focused_sig.startswith("nav_"):
                self._long_press_tried = True
                return Action("LONG_PRESS", "OK", rule="favorite_long_press",
                              thought="Long-press OK trên '%s' để lưu kênh yêu thích"
                                      % focused_text[:30])

        # -- 1. Mission có dialog đích mà dialog chưa mở: bấm OK trên focused.
        # H13: mission có goto_texts mà tới được đây nghĩa là đã đứng trên
        # hàng đích (luật 1b chặn mọi trường hợp khác) — nhưng giữ 1 lớp
        # phòng thủ: nếu _focus_on_text không còn khớp thì quay lại cuộn,
        # tuyệt đối không OK mù.
        if m.needs_dialog and not ui_state.get("has_dialog"):
            if m.goto_texts and not self._focus_on_text(ui_state, m.goto_texts) \
                    and not self._on_episode_chip(ui_state):
                goto = self._goto_text_action(ui_state, m.goto_texts)
                if goto is not None:
                    return goto
                return self._goto_scroll_action(m, "Mất dấu hàng đích")
            # An explicit action takes priority over the top-band heuristic.
            # On portrait phones the real episode button can sit in the top 16%.
            focus_id = focused_sig.partition("#")[0]
            if m.name == "MISSION_PHIM_EPISODE_PICKER_AND_FAVORITE" and focus_id == "btnHeroEpisodes":
                return Action("KEY", "OK", rule="open_episode_picker",
                              thought="Mở Chọn tập từ nút của phim đang giới thiệu")
            if m.name == "MISSION_PLAYER_SETTINGS_DIALOG" and act.endswith(".PlayerActivity"):
                if focus_id == "qualityBtn":
                    return Action("KEY", "OK", rule="open_player_settings",
                                  thought="Mở Cài đặt trình phát từ nút bánh răng")
                if focus_id in ("backBtn", "floatingSkipIntroBtn", "phoneSeekBar"):
                    return Action("KEY", "DPAD_DOWN", rule="to_control_deck",
                                  thought="Xuống dải điều khiển để tới nút Cài đặt")
                goto = self._goto_view_action(ui_state, ["qualityBtn"])
                if goto is not None:
                    return goto
                return Action("KEY", "OK", rule="wake_osd",
                              thought="Gọi bảng điều khiển để tìm nút Cài đặt")
            if focused_sig != "NONE":
                # CI-T13 (run 48173528565): hero CTA 'Xem trực tiếp' KHÔNG bao
                # giờ mở dialog — bấm OK ở đó mở thẳng PlayerActivity, và guard
                # 'OK mở PLAYER thay vì dialog' FAIL oan cho ROOM_PICKER. Xuống
                # thẻ trận trước rồi mới OK.
                if focused_sig.startswith("heroPlay"):
                    return Action("KEY", "DPAD_DOWN", rule="skip_hero_cta",
                                  thought="Focus đang ở nút 'Xem trực tiếp' của hero — "
                                          "OK ở đây mở player, không mở dialog; xuống thẻ trận")
                # CI-T16 (run 48200056246): focus ở DẢI TRÊN (app bar / hàng chip
                # lọc, y < 200) không bao giờ mở dialog — bấm OK chỉ chọn lại
                # filter đang chọn (3 bước phí, mission ROOM_PICKER hết bước).
                _mb = re.search(r"\[(\d+),(\d+)\]", focused_sig)
                if _mb:
                    # Dải trên = app bar / hàng chip. Ngưỡng phải theo chiều cao
                    # màn hình: 200px đúng cho TV 1080p, nhưng phone 1080x2400 có
                    # nút home ở y=241 nên luật cũ không bắt được -> driver bấm OK
                    # 5 lần vào nút home và mission hết bước (run 48438895115).
                    try:
                        _vh = int(self.device.viewport()[1])
                    except Exception:
                        _vh = 1080
                    _top_band = max(200, int(_vh * 0.16))
                    if int(_mb.group(2)) < _top_band:
                        return Action("KEY", "DPAD_DOWN", rule="skip_top_band",
                                      thought="Focus ở dải trên ('%s') — OK không mở dialog; "
                                              "xuống vùng nội dung trước" % (focused_text or "")[:24])
                return Action("KEY", "OK", rule="open_dialog",
                              thought="Mở dialog đích từ '%s'" % focused_text[:30])

        # -- 2. Mục tiêu là một view đích (VD railPanel): di chuyển tới nó.
        if m.required_views and not (set(m.required_views) & gate.views_seen):
            # Panel chọn kênh của player KHÔNG mở bằng cách đi hướng tới nó —
            # phải bấm LEFT (PlayerActivity: isIptvMode && DPAD_LEFT ->
            # openChannelSidebar). Nếu OSD đang hiện thì cú LEFT đầu chỉ di
            # chuyển focus trong OSD, nên bấm lại (tối đa 4 lần) — run
            # 48245386104 driver đi DPAD_DOWN 10 bước vì rơi vào seek_view.
            if "sidebarCloseBtn" in (m.required_views or []) and "PlayerActivity" in act:
                tries = getattr(self, "_drawer_tries", {})
                n = tries.get(m.name, 0)
                if n < 4:
                    tries[m.name] = n + 1
                    self._drawer_tries = tries
                    return Action("KEY", "DPAD_LEFT", rule="open_channel_drawer",
                                  thought="Mở panel chọn kênh bằng DPAD_LEFT (lần %d)" % (n + 1))
            if "rail" in m.name.lower():
                return Action("KEY", "DPAD_LEFT", rule="open_rail",
                              thought="Mở sidebar rail bằng DPAD_LEFT")
            goto = self._goto_view_action(ui_state, m.required_views)
            if goto is not None:
                return goto
            return Action("KEY", "DPAD_DOWN", rule="seek_view",
                          thought="Đi tìm view đích %s" % m.required_views[0])

        # -- 3. Player mission: vào player thì mở OSD / kiểm tra stream.
        if "PlayerActivity" in act or "WebPlayerActivity" in act:
            # Trang lỗi tải (ERR_CONNECTION_RESET…) có nút THỬ LẠI — bấm
            # OK lên nó trước mọi luật stream/OSD khác (trial 10 mission
            # #14: probe mù DPAD_RIGHT rồi kẹt cấp 2 ~2 phút QA).
            retry = self._webplayer_retry_action(ui_state)
            if retry is not None:
                return retry
            # Mission drawer chọn kênh: trong trình phát IPTV, LEFT mở drawer
            # (PlayerActivity: isIptvMode && DPAD_LEFT -> openChannelSidebar).
            # Điều kiện phải là VIEW của drawer chứ không phải text 'Danh sách
            # kênh' — OSD cũng có nút cùng nhãn nên text luôn thấy, rule cũ
            # không bao giờ bấm LEFT (run 48237068339).
            if "PlayerActivity" in act and "sidebarCloseBtn" in (m.required_views or []):
                if "sidebarCloseBtn" not in gate.views_seen:
                    opened = getattr(self, "_drawer_missions", set())
                    if m.name not in opened:
                        opened.add(m.name)
                        self._drawer_missions = opened
                        return Action("KEY", "DPAD_LEFT", rule="open_channel_drawer",
                                      thought="Mở drawer chọn kênh bằng DPAD_LEFT")
            # F63 (§15.27): mission kiểm lại WebPlayer phát thật — TUYỆT
            # ĐỐI không bấm phím trong WebPlayerActivity: DPAD_LEFT/RIGHT
            # = webSeekBy(+-10) (WebPlayerActivity.dispatchKeyEvent),
            # OK/DPAD_CENTER = toggle play/pause khi focus ở WebView — mọi
            # phím đều làm nhiễu mẫu vị trí phát. Driver chỉ WAIT để app
            # tự phát (ensureEmbedAutoplay + watchdog của app lo phần
            # khởi động; nút THỬ LẠI vẫn được xử lý ở retry phía trên).
            if getattr(m, "needs_webplayer_real_playback", False) \
                    and "WebPlayerActivity" in act:
                return Action("WAIT", "3.0", rule="wp_realplay_hold",
                              thought="Giữ WebPlayer phát — chờ lấy mẫu vị "
                                      "trí phát cách nhau >=20s, không bấm "
                                      "phím (tránh tua/pause làm nhiễu F63)")
            if m.needs_motion and not gate.motion_seen:
                if "WebPlayerActivity" in act:
                    # H14 (trial 12 run 43328505259, mission #14 FAIL):
                    # step 2 rule play_webplayer bấm OK vào WebView TRONG
                    # LÚC ĐANG TẢI — cú OK đó nhiều khả năng pause embed
                    # vừa autoplay (video dừng ở 00:05, đứng yên 8 lần đọc)
                    # rồi driver chỉ WAIT tới hết bước, dù focus đã rơi đúng
                    # btnWebPlayPause của app mà không bấm. Giờ:
                    # (1) loading_screen còn hiện -> CHỈ WAIT, không OK mù
                    #     vào vùng video;
                    # (2) video ĐO ĐƯỢC đứng yên (is_playing=False,
                    #     _wp_frozen_streak >= 2 quan sát liên tiếp qua
                    #     note_state) -> re-fire Play, tối đa 2 lần/mission
                    #     (tránh loop toggle pause/play);
                    # (3) focus chưa ở vùng an-toàn-cho-OK (WebView/nút
                    #     play) -> đi tới btnWebPlayPause trước, không OK
                    #     lên nút khác.
                    if ui_state.get("loading_screen"):
                        return Action("WAIT", "2.0", rule="wait_stream",
                                      thought="WebPlayer đang tải — chỉ chờ, "
                                              "không OK vào vùng video")
                    if self._wp_frozen_streak >= 2 \
                            and self._wp_replay_count < 2:
                        if self._wp_play_focus_ok(ui_state):
                            self._wp_replay_count += 1
                            _streak = self._wp_frozen_streak
                            # Reset streak: re-play kế tiếp phải chờ thêm
                            # >= 2 quan sát đứng yên MỚI — nếu không 2 cú
                            # OK bắn liền nhau trước khi motion kịp đo được
                            # sẽ toggle pause->play->pause (loop).
                            self._wp_frozen_streak = 0
                            return Action(
                                "KEY", "OK", rule="play_webplayer",
                                thought="Video đo được đứng yên %d quan sát "
                                        "(is_playing=False) — bấm Play lại "
                                        "(lần %d/2)" % (_streak,
                                                        self._wp_replay_count))
                        goto_play = self._goto_view_action(
                            ui_state, ["btnWebPlayPause", "btnWebPlay"])
                        if goto_play is not None:
                            goto_play.rule = "goto_play_button"
                            goto_play.thought = ("Focus chưa ở nút play — đi "
                                                 "tới btnWebPlayPause trước "
                                                 "khi bấm Play lại")
                            return goto_play
                    return Action("WAIT", "2.0", rule="wait_stream",
                                  thought="Chờ video tải và chuyển động")
                if m.name == "MISSION_PLAYER_STREAMING_AND_CONTROLS" \
                        and ui_state.get("loading_screen"):
                    self._player_loading_wait_streak += 1
                    if self._player_loading_wait_streak >= 3 \
                            and self._player_retry_other < 1:
                        self._player_retry_other += 1
                        self._player_loading_wait_streak = 0
                        self._pending_next_live_step = True
                        return Action("KEY", "BACK", rule="retry_next_live_match",
                                      thought="Luồng trận đang tải quá lâu (3 bước) — "
                                              "BACK chọn trận LIVE khác")
                else:
                    self._player_loading_wait_streak = 0
                return Action("WAIT", "2.0", rule="wait_stream",
                              thought="Chờ video tải và chuyển động")
            # H4: IPTV_EPG — kênh ĐÃ phát (motion_seen) thì GIỮ NGUYÊN, không
            # bấm probe DPAD_RIGHT. Runner gọi vision-confirm ở observation
            # kế tiếp khi gate đủ tín hiệu rẻ; bấm lung tung lúc này có thể
            # nhảy kênh / rơi vào màn 'Đang tải luồng...' đúng lúc vision soi
            # (trial 5: kênh phát thật ở bước trước nhưng vision kiểm trên
            # khung tải luồng, deny oan). Chỉ giữ mission này (theo tên) để
            # không đổi hành vi ExoPlayer/VOD.
            if m.name == "MISSION_IPTV_EPG_AND_ZAPPING_PLAYER" \
                    and gate.motion_seen:
                return Action("WAIT", "2.0", rule="hold_playing_channel",
                              thought="Kênh IPTV đang phát — giữ nguyên khung phát "
                                      "để vision xác nhận, không bấm kẻo rơi vào "
                                      "màn tải luồng")
            if focused_sig == "NONE":
                return Action("KEY", "OK", rule="wake_osd",
                              thought="OSD ẩn (focus NONE) — bấm OK gọi OSD lên")
            return Action("KEY", "DPAD_RIGHT", rule="probe_player",
                          thought="Thử điều khiển player (tua/phải)")

        # -- 3b. H3: mission tìm text mục tiêu (goto_texts, không cần dialog)
        # mà gate chưa thấy trong dump thì QUÉT CHÉO DOWN/RIGHT xen kẽ thay
        # vì explore DOWN,DOWN,RIGHT. Trial 5 (run 43183031119): explore cũ
        # dao động A-B-A-B giữa 2 thẻ NBL/JLC (badge 'SOCO') — DPAD_DOWN từ
        # thẻ này lại rơi về thẻ kia nên không bao giờ xuống tới hàng có
        # 'COLA'. Đi chéo (DOWN đổi hàng, RIGHT đổi cột rồi mới DOWN tiếp)
        # thoát được vòng lặp focus hình học đó. Text đã thấy thì không quét
        # nữa (gate sẽ PASS ở observation sau).
        if m.goto_texts and not m.needs_dialog \
                and "PlayerActivity" not in act \
                and "WebPlayerActivity" not in act:
            _want = [t for t in m.goto_texts if t not in gate.texts_seen]
            if _want:
                self._seek_idx += 1
                if self._seek_idx % 2 == 1:
                    return Action("KEY", "DPAD_DOWN", rule="seek_target_text",
                                  thought="Chưa thấy text '%s' trong dump — "
                                          "quét xuống hàng tiếp theo tìm" % _want[0])
                return Action("KEY", "DPAD_RIGHT", rule="seek_target_text",
                              thought="Chưa thấy text '%s' trong dump — "
                                      "đổi cột trong hàng rồi quét xuống tiếp" % _want[0])

        # -- 4. Khám phá có hướng: xen kẽ DOWN / RIGHT, ưu tiên DOWN qua các hàng.
        self._explore_idx += 1
        if self._explore_idx % 3 == 0:
            return Action("KEY", "DPAD_RIGHT", rule="explore:right",
                          thought="Cuộn ngang trong hàng hiện tại")
        return Action("KEY", "DPAD_DOWN", rule="explore:down",
                      thought="Đi xuống hàng/mục tiếp theo")

    def execute(self, action):
        """Thực thi action trên thiết bị. Trả (ok, settle_s)."""
        d = self.device
        t = action.type
        p = action.param or ""
        if t == "KEY":
            key = p.upper()
            if key in ("DOUBLE_BACK", "BACK_DOUBLE", "BACK2"):
                d.send_key("BACK")
                import time as _t
                _t.sleep(0.2)
                d.send_key("BACK")
                _t.sleep(0.9)
                return True, 0.9
            d.send_key(key or "DPAD_DOWN")
            import time as _t
            _t.sleep(0.45)
            self._last_action = "%s %s" % (t, key)
            return True, 0.45
        if t == "LONG_PRESS":
            d.send_long_press(p or "OK")
            import time as _t
            _t.sleep(0.75)
            return True, 0.75
        if t == "KEYPAD":
            d.send_keypad_digits(str(p or "1"))
            import time as _t
            _t.sleep(0.8)
            return True, 0.8
        if t == "SWITCH_TAB":
            try:
                ok = d.switch_tab(int(p))
            except Exception:
                return False, 0.0
            import time as _t
            _t.sleep(0.35)
            self._last_action = "%s %s" % (t, p)
            return (bool(ok) if ok is not None else True), 0.35
        if t == "OPEN_HOME":
            d.open_home()
            import time as _t
            _t.sleep(1.8)
            return True, 1.8
        if t == "LAUNCH_WEB_PLAYER":
            d.launch_web_player()
            import time as _t
            _t.sleep(2.5)
            return True, 2.5
        if t == "LAUNCH_VOD_PLAYER":
            d.launch_vod_player()
            import time as _t
            _t.sleep(6.0)
            return True, 6.0
        if t == "LAUNCH_MULTIVIEW":
            d.launch_multiview()
            import time as _t
            _t.sleep(2.5)
            return True, 2.5
        if t == "TEXT":
            d.input_text(p or "uefa")
            import time as _t
            _t.sleep(0.55)
            return True, 0.55
        if t == "TEXT_RAW":
            d.input_text_raw(p or "")
            import time as _t
            _t.sleep(0.8)
            return True, 0.8
        if t == "TAP":
            try:
                xs, ys = str(p).split(",")[:2]
                d.tap_xy(int(xs), int(ys))
            except Exception:
                return False, 0.0
            import time as _t
            _t.sleep(0.9)
            return True, 0.9
        if t == "LONG_TAP":
            try:
                xs, ys = str(p).split(",")[:2]
                d.long_press_xy(int(xs), int(ys))
            except Exception:
                return False, 0.0
            import time as _t
            _t.sleep(0.9)
            return True, 0.9
        if t == "WAIT":
            try:
                import time as _t
                _t.sleep(float(p or "1.5"))
                return True, float(p or "1.5")
            except ValueError:
                import time as _t
                _t.sleep(1.0)
                return True, 1.0
        if t == "FAIL":
            return False, 0.0
        return False, 0.0
