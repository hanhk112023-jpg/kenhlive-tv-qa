#!/usr/bin/env python3
"""KenhLive Realtime QA — mission specs (mục tiêu bằng chứng, không kịch bản).

15 mission (v7.7.9 7-tab: Truc tiep 0, Lich 1, Truyen hinh 2, Tim kiem 3, Cai dat 4, Phim 5, Hub 6): 8 mission cũ đã renumber + 7 mission Schedule/Settings/Hub đã bỏ (17 mission gốc — VOD và WebPlayer tách riêng
thành 2 mission nhưng tổng vẫn 17 vì Home Hub cũ đã bỏ — + 1 mission
CI-T8 MISSION_SCHEDULE_LIVE_DIRECTED) + 3 mission tour đủ màn sau trial 9
(DESIGN §15.23: Cài đặt storage dialog, Cài đặt Telegram QR, MultiView)
+ 1 mission kiểm lại F63 sau trial 10 (DESIGN §15.27:
MISSION_VOD_WEBPLAYER_REAL_PLAYBACK — WebPlayer phát thật theo vị trí
phát, không tính motion logo).
Mỗi mission khai TÍN HIỆU CẦN CÓ, không khai từng bước bấm — driver tự chọn
hành động theo trạng thái. required_texts so khớp case-insensitive trên text
của UI dump (tên hiển thị thật của app).
"""
from gate import MissionSpec

QUICK_KEEP = {
    "MISSION_COLD_START",
    "MISSION_IPTV_CATEGORIES_AND_FAVORITES",
    "MISSION_IPTV_PLAYER_CHANNEL_DRAWER",
    "MISSION_VOD_PLAYER_EPISODE_PANEL",
    "MISSION_PHIM_NGUONC_AND_CATEGORIES",
    "MISSION_PLAYER_SETTINGS_DIALOG",
}

ALL_MISSIONS = [
    MissionSpec(
        "MISSION_COLD_START",
        "Khởi Động Lạnh & Màn Hình Chính",
        "Mở app từ trạng thái tắt, màn hình chính nạp đủ dữ liệu, focus xuất hiện.",
        max_steps=5, min_steps=3,
        required_activity="MainActivity",
        required_texts=["trang chủ"],
        target_desc="màn hình chính KenhLive đã nạp, nav TRANG CHỦ hiển thị",
        tab=0,
    ),
    MissionSpec(
        "MISSION_IPTV_ADD_SOURCE",
        "Thêm Nguồn IPTV Bằng Link Thật (AI tự thao tác)",
        "App không có kênh sẵn: AI mở tab Truyền hình, bấm nút thêm, gõ link "
        "playlist THẬT (short link tinyurl, không có đuôi .m3u) vào ô link, lưu và "
        "xác nhận lưới kênh thật xuất hiện. Đây là kiểm chứng luồng người dùng thật, "
        "không seed SharedPreferences.",
        max_steps=20, min_steps=5,
        required_activity="MainActivity",
        # Nhóm kênh do app tự sắp xếp, KHÔNG phải tên kênh: tên kênh nằm trong
        # contentDescription của card nên uiautomator không trả về text cho
        # required_texts (chạy 47587483019: AI đã thêm nguồn thành công, toast
        # "Đã thêm nguồn: 443 kênh", lưới hiện nhóm VTV/HTV/SCTV/TVB..., nhưng
        # gate vẫn FAIL vì tên kênh không có trong UI dump).
        # CI-T14: chip nhóm kênh đã bỏ khỏi UI nên 'thiết yếu' không còn.
        # Bằng chứng: tiêu đề drawer quản lý nguồn chỉ hiện khi nguồn đã vào store.
        required_texts=["quản lý nguồn iptv (1)"],
        target_desc="tab Truyền hình hiển thị lưới kênh IPTV sau khi thêm nguồn bằng link thật",
        tab=2, input_text="https://tinyurl.com/vmttvchatting",
    ),
    MissionSpec(
        "MISSION_IPTV_ADD_SOURCE_VIETANHTV",
        "Thêm Nguồn IPTV Thứ 2 (Link VietAnhTV, nguồn chặn UA)",
        "AI thêm nguồn thứ hai bằng link thật https://tinyurl.com/Khanhj. Nguồn này "
        "trả 403 nếu request mang User-Agent kiểu trình duyệt, nên mission này "
        "kiểm chứng luồng tải playlist với UA media player.",
        max_steps=22, min_steps=5,
        required_activity="MainActivity",
        # Bằng chứng qua hộp thoại QUẢN LÝ NGUỒN (long-press nút "+"): tiêu đề
        # của nó chỉ xuất hiện khi dialog quản lý mở thật. KHÔNG dùng URL
        # "tinyurl.com/Khanhj" làm required_text — chuỗi đó có sẵn trong ô URL
        # của dialog thêm nguồn ngay khi gõ (chạy 47618057240 PASS giả).
        required_texts=["quản lý nguồn iptv (2)"],
        target_desc="hộp thoại quản lý nguồn IPTV liệt kê nguồn tinyurl.com/Khanhj sau khi thêm",
        tab=2, input_text="https://tinyurl.com/Khanhj",
    ),
    MissionSpec(
        "MISSION_SPORTS_MULTI_SOURCE",
        "Thể Thao Đa Nguồn & Cuộn Ngang Sâu",
        "Duyệt các hàng đài độc lập (ColaTV/Soco, Gà Vàng, Khán Đài). "
        "CI-T6: text mục tiêu cũ 'socolive' KHÔNG TỒN TẠI dạng text trên màn "
        "hình (chỉ có nhãn 'COLA'/'SOCO' trên card + 'BLV [ColaTV]' trong "
        "phụ đề hero, VISUAL-REVIEW CI-T5 §4) nên mission không bao giờ PASS "
        "được bằng text đó — đổi sang tín hiệu kiểm chứng được 'cola' "
        "(khớp cả 'COLA' lẫn 'ColaTV'). "
        "H3 (trial 5 run 43183031119): driver explore DOWN/RIGHT dao động "
        "A-B-A-B giữa 2 thẻ NBL/JLC (chỉ có badge 'SOCO') suốt 8 bước, không "
        "bao giờ tới hàng có 'COLA' — app CÓ hiện 'COLA' ở thẻ khác cùng "
        "tab (step_036 'Aus Champ COLA'). Giờ driver quét chéo DOWN/RIGHT "
        "theo goto_texts cho tới khi text xuất hiện trong dump (max_steps "
        "8 -> 10 để đủ chỗ quét).",
        max_steps=10, min_steps=4,
        required_activity="MainActivity",
        required_texts=["cola"],
        target_desc="hàng trận đấu của đài ColaTV hiển thị trên tab Trực tiếp",
        tab=0, goto_texts=["cola"],
    ),
    MissionSpec(
        "MISSION_SPORTS_ROOM_PICKER",
        "Hộp Thoại Chọn Phòng BLV",
        "Mở RoomPickerDialog trên thẻ trận đấu, duyệt phòng BLV, đóng bằng BACK.",
        max_steps=6, min_steps=4,
        required_activity="MainActivity",
        required_texts=["blv"],
        needs_dialog=True,
        target_desc="hộp thoại chọn phòng BLV đang mở với danh sách phòng",
        tab=0, needs_scroll_top=True,
    ),
    MissionSpec(
        "MISSION_PLAYER_STREAMING_AND_CONTROLS",
        "Trình Phát Video ExoPlayer & Phím Tắt",
        "Mở phát trận đấu, video chuyển động thật, phím tắt A/B/Menu phản hồi. "
        "CI-T9 nhóm B mục (3): CHỈ mở trận ĐANG ĐÁ (badge LIVE/TRỰC TIẾP, "
        "hoặc giờ kickoff hôm nay đã qua) — TUYỆT ĐỐI không mở trận SẮP ĐÁ/"
        "tương lai (Thử 3: mở nhầm KUW–SYR đá ngày mai 21:00 nên player "
        "'Đang tải luồng...' vô hạn). Run không có trận đang đá nào để chọn "
        "thì UNVERIFIED (chưa kiểm được), không FAIL oan.",
        max_steps=10, min_steps=4,
        required_activity="PlayerActivity",
        needs_motion=True, needs_vision=True,
        target_desc="trình phát PlayerActivity đang phát video thể thao trực tiếp thật (bóng đá, bóng rổ…) của một trận đang diễn ra (LIVE/TRỰC TIẾP)",
        tab=0, needs_scroll_top=True, requires_live_row=True,
    ),
    MissionSpec(
        "MISSION_IPTV_CATEGORIES_AND_FAVORITES",
        "Truyền Hình IPTV, Lưới Kênh & Kênh Yêu Thích",
        "Tab IPTV: danh mục kênh, long-press OK lưu yêu thích, dialog M3U. "
        "CI-T6: text mục tiêu cũ 'tv360' KHÔNG TỒN TẠI dạng text trong dump "
        "(chỉ tồn tại dạng ẢNH logo + chip danh mục bị cắt còn 'T', "
        "VISUAL-REVIEW CI-T5 §4) nên mission không bao giờ PASS được bằng "
        "text đó — đổi sang tín hiệu kiểm chứng được 'kênh' (header hàng "
        "'Địa Phương — 66 kênh' và các header đếm kênh khác trên lưới).",
        max_steps=10, min_steps=4,
        required_activity="MainActivity",
        # CI-T14: chip nhóm đã bỏ; 'kênh' là tín hiệu docstring này đã chốt
        # (header hàng 'Địa Phương — 66 kênh' và các header đếm kênh trên lưới).
        required_texts=["kênh"],
        target_desc="tab Truyền hình hiển thị lưới kênh IPTV với các hàng danh mục",
        tab=2, needs_scroll_top=True, needs_long_press=True,
    ),
    MissionSpec(
        "MISSION_IPTV_EPG_AND_ZAPPING_PLAYER",
        "Hero Preview IPTV, EPG & Nhảy Kênh",
        "Hero Preview + EPG theo giờ, mở phát toàn màn hình, gõ số nhảy kênh. "
        "CI-T7 mục 8: CI-T6 PASS mềm — frame chỉ thấy list kênh, không thấy "
        "EPG text — nên mission này bắt buộc vision_confirm (xác nhận có "
        "thấy tên kênh + thông tin EPG/lịch phát sóng trong frame), không "
        "PASS cứng khi chỉ thấy list. "
        "H4 (trial 5 run 43183031119): target cũ SAI với app thật — OSD "
        "player chỉ hiện TÊN KÊNH, KHÔNG có thông tin EPG (tên/giờ chương "
        "trình); EPG chỉ có ở thẻ lưới (step_041: 'Khám phá Việt Nam…' dưới "
        "tên kênh). Vision xác nhận đúng lúc kênh đang phát (tour t≈95s, "
        "VTV Cần Thơ, motion 10.37) nhưng driver SWITCH_TAB giết player rồi "
        "vision chạy trên khung lưới/khung tải luồng nên 2× deny oan. Giờ "
        "target vision chỉ đòi tên kênh + đang phát (đúng cái OSD hiện); "
        "EPG lấy từ thẻ lưới qua required_texts=['kênh'] — bằng chứng lưới "
        "đã thấy trong mission. Driver giữ kênh đang phát + không SWITCH_TAB "
        "trong player (xem driver.py).",
        # CI-T11 (run 48089728503): 7 bước là quá ngắn cho kênh IPTV công
        # cộng — kênh '360 Golf' còn 'Đang tải luồng...' khi hết bước nên
        # mission FAIL vì 'video chưa từng chuyển động', dù lần chạy trước
        # (cùng APK) PASS. Nới lên 10 để kênh chậm có thời gian lên hình.
        max_steps=10, min_steps=3,
        required_activity="PlayerActivity",
        required_texts=["kênh"],
        needs_motion=True, needs_vision=True,
        # Player IPTV: OK mở sidebar kênh mới hiện tên kênh; frame player
        # thường chỉ thấy video (OSD không tự hiện) -> vision xác nhận KHUNG
        # HÌNH VIDEO THẬT đang phát, không đòi tên kênh trên OSD (chạy
        # 47601484288: đòi "tên kênh đang phát" -> vision deny 2 lần dù video
        # chạy thật). Bằng chứng lưới (text 'kênh') lấy từ thẻ lưới.
        target_desc="trình phát IPTV đang phát video truyền hình thật (khung hình video thật, không phải màn hình đen/đang tải)",
        tab=2,
    ),
    MissionSpec(
        "MISSION_IPTV_PLAYER_CHANNEL_DRAWER",
        "Drawer Chọn Kênh Trong Trình Phát IPTV",
        "Vào trình phát IPTV rồi bấm LEFT để mở drawer chọn kênh bên trái: "
        "kiểm chứng drawer mở được, có tiêu đề 'Danh sách kênh' và danh sách "
        "kênh cuộn được. Không có mission nào từng mở drawer này nên giao diện "
        "drawer chưa từng được chụp khung hình để đánh giá.",
        max_steps=12, min_steps=3,
        required_activity="PlayerActivity",
        # Chốt bằng TIÊU ĐỀ panel ('CHỌN KÊNH TRUYỀN HÌNH') — nhãn này chỉ có
        # trong panel; 'Danh sách kênh' thì trùng với nút OSD nên từng PASS
        # oan (run 48237068339). View id không dùng được: uiautomator trả về
        # node 'view#' chung cho panel (run 48259961914).
        # Người dùng yêu cầu BỎ tiêu đề 'CHỌN KÊNH TRUYỀN HÌNH' khỏi panel
        # (run 48295276147 FAIL vì gate vẫn đòi chuỗi đó). Bằng chứng mới:
        # hàng chip lọc nhóm kênh chỉ tồn tại trong panel này — tab Truyền
        # hình đã bỏ hết chip lọc nên 'tất cả' không xuất hiện ở lưới.
        required_texts=["tất cả"],
        # Đi tới nút OSD 'Danh sách kênh' rồi OK — đó là đường người dùng mở
        # panel; bấm LEFT chỉ di chuyển focus trong OSD.
        goto_texts=["Danh sách kênh"],
        target_desc="panel chọn kênh bên phải của trình phát IPTV đang mở",
        tab=2,
    ),
    MissionSpec(
        "MISSION_VOD_PLAYER_EPISODE_PANEL",
        "Panel Chọn Tập Trong Trình Phát VOD",
        "Từ trình phát VOD mở OSD và bấm 'Chọn tập': panel chọn tập phải mở "
        "bên PHẢI (không phải dialog giữa màn hình) với danh sách tập. "
        "Người dùng yêu cầu rõ: giao diện chọn tập kiểu panel chỉ dành cho "
        "TRONG trình phát; mở từ tab Kho Phim vẫn là dialog giữa màn hình.",
        max_steps=12, min_steps=3,
        required_activity="PlayerActivity",
        # View id của lưới tập không có trong dump (node 'view#' chung), nên
        # chốt bằng text chỉ xuất hiện khi panel mở. 'Sắp xếp tập' KHÔNG dùng
        # được: phim chỉ có 1 tập ('Full') thì nút sắp xếp bị ẩn -> mission
        # FAIL oan (run 48311988329). 'ĐANG PHÁT' chỉ có ở hàng tập đang phát
        # trong panel (OSD của player VOD không có chuỗi này).
        required_texts=["đang phát"],
        # Không khai needs_dialog thì driver coi panel là dialog lạ và bấm
        # BACK đóng nó ngay (run 48252059092: panel mở 4 lần, BACK 4 lần).
        needs_dialog=True,
        directed_launch="LAUNCH_VOD_PLAYER",
        target_desc="panel chọn tập bên phải đang mở trong trình phát VOD",
        goto_texts=["Chọn tập"],
    ),
    MissionSpec(
        "MISSION_PHIM_NGUONC_AND_CATEGORIES",
        "Kho Phim NguonC & Apple Pills",
        "Tab Kho Phim: hero phim + pills thể loại, focus hạ cánh đúng nút XEM NGAY.",
        max_steps=5, min_steps=3,
        required_activity="MainActivity",
        required_texts=["kho phim"],
        target_desc="tab Kho Phim với hero phim và pills thể loại",
        tab=5,
    ),
    MissionSpec(
        "MISSION_PHIM_EPISODE_PICKER_AND_FAVORITE",
        "Hộp Thoại Chọn Tập, Lưu Phim & Đổi Spotlight",
        "Nút CHỌN TẬP mở EpisodePickerDialog, LƯU PHIM, ĐỔI PHIM chuyển Spotlight.",
        max_steps=9, min_steps=4,
        required_activity="MainActivity",
        required_texts=["tập"],
        needs_dialog=True,
        target_desc="hộp thoại chọn tập phim đang mở với danh sách tập",
        tab=5, goto_texts=["CHỌN TẬP"],
    ),
    MissionSpec(
        "MISSION_VOD_PLAYER_SEEK_AND_RESUME",
        "Trình Phát Web (WebPlayerActivity), Tua JS & Tiếp Tục Xem",
        "WebPlayer bằng deep-link open=webplayer (phim embed THẬT), tua D-pad qua JS, "
        "toggle Play/Pause, thoát lưu tiến độ vào hàng Tiếp Tục Xem. "
        "H1 (trial 9 run 43217017298): OSD WebPlayer KHÔNG CÓ đồng hồ phát "
        "nên gate không đòi đọc đồng hồ (playback_no_clock) — bằng chứng phát "
        "là motion + vision; mission #14 FAIL oan ở trial 9 vì gate cũ đòi đọc "
        "đồng hồ không tồn tại.",
        max_steps=10, min_steps=4,
        required_activity="WebPlayerActivity",
        needs_motion=True, needs_vision=True, needs_playback_progress=True,
        playback_no_clock=True,
        directed_launch="LAUNCH_WEB_PLAYER",
        target_desc="WebPlayerActivity đang phát phim embed thật",
    ),
    MissionSpec(
        "MISSION_WEBPLAYER_DIRECTED_REAL_FILM",
        "WebPlayer Có Định Hướng: Phim Embed Thật, Phát/Tạm Dừng/Tua/Tốc Độ",
        "Mission có định hướng (KL8 Task 12): deep-link open=webplayer với tập embed "
        "thật TRƯỚC vòng driver; trong WebPlayer: VERIFY_STREAM (motion), OSD, tua ±, "
        "tạm dừng/phát lại, nút Tốc độ nếu hiện (probe F47). "
        "H1 (trial 9 run 43217017298): như mission VOD — OSD WebPlayer không có "
        "đồng hồ nên gate không đòi đọc (playback_no_clock).",
        max_steps=12, min_steps=4,
        required_activity="WebPlayerActivity",
        needs_motion=True, needs_vision=True, needs_playback_progress=True,
        playback_no_clock=True,
        directed_launch="LAUNCH_WEB_PLAYER",
        target_desc="WebPlayerActivity đang phát phim embed thật, OSD điều khiển hiển thị",
    ),
    MissionSpec(
        "MISSION_VOD_WEBPLAYER_REAL_PLAYBACK",
        "WebPlayer Phát Thật: Vị Trí Phát Tăng + Cảnh Đổi (Kiểm Lại F63)",
        "F63 (trial 10 run 43227207645) đang bị đặt dấu hỏi: mission #15 "
        "PASS dựa trên motion 5.25 ở step_062 nhưng FRAME-AUDIT soi 7 khung "
        "liên tiếp (w_011–w_017) thấy player ĐÓNG BĂNG ở 00:10/46:01 — màn "
        "đen + logo 'io' + vòng ▶ (paused), đồng hồ không nhích; motion đó "
        "rất có thể chỉ là logo 'io' xoay. Mission này chạy NGAY SAU #15 "
        "(cùng đường mở VOD, ít xâm lấn hơn sửa luật PASS của #15): giữ "
        "WebPlayer ~1 phút, lấy 2 mẫu vị trí phát THẬT cách nhau >=20s qua "
        "probe JS của app (WebPlayerActivity.queryPlaybackPosition -> "
        "currentPositionMs -> watch_history.position_ms, đọc qua run-as — "
        "KHÔNG OCR đồng hồ) và so cảnh video giữa 2 frame >=10s (loại trừ "
        "chrome + hộp logo giữa). PASS chỉ khi vị trí phát tăng >=15s ở cửa "
        "sổ CUỐI + cảnh đổi thật; player lỗi giữa chừng -> FAIL; kênh probe "
        "không đọc được -> UNVERIFIED. Driver chỉ WAIT trong WebPlayer: "
        "DPAD_LEFT/RIGHT = webSeekBy(+-10), OK = toggle play/pause — mọi "
        "phím đều làm nhiễu mẫu. needs_vision=False cố ý: vision không "
        "phân biệt được logo xoay vs cảnh phim (chính là lỗ hổng F63), "
        "position+scene là bằng chứng mạnh hơn.",
        max_steps=10, min_steps=4,
        required_activity="WebPlayerActivity",
        needs_motion=True,
        needs_webplayer_real_playback=True,
        directed_launch="LAUNCH_WEB_PLAYER",
        target_desc="WebPlayerActivity đang phát phim embed thật — vị trí phát tăng theo thời gian thực",
    ),
    MissionSpec(
        "MISSION_PLAYER_SETTINGS_DIALOG",
        "Trình Phát Native, Dialog Cài Đặt Thống Nhất",
        "PlayerActivity mặt VOD bằng deep-link open=vodplayer (tập m3u8 THẬT): mở OSD, "
        "nút Cài Đặt mở dialog thống nhất, tua/pause, phím tắt A/B/MENU.",
        max_steps=19, min_steps=4,
        required_activity="PlayerActivity",
        needs_dialog=True,
        directed_launch="LAUNCH_VOD_PLAYER",
        target_desc="dialog Cài đặt trình phát đang mở trên PlayerActivity mặt VOD",
    ),
    MissionSpec(
        "MISSION_HOME_HUB",
        "Cổng Hub 3 Mục & Nút Tìm Nhanh / Cài Đặt",
        "Tab Cổng Hub (TAB_HUB=6): 3 thẻ cổng Thể thao, Rạp phim, Truyền hình "
        "cùng nút Tìm nhanh và Cài đặt hiển thị rõ ràng, focus D-pad sắc nét.",
        max_steps=6, min_steps=3,
        required_activity="MainActivity",
        required_texts=["xem thể thao", "khám phá phim"],
        target_desc="màn hình Cổng Hub Obsidian Glass với 3 cổng Thể thao, Rạp phim, Truyền hình",
        tab=6,
    ),
    MissionSpec(
        "MISSION_SETTINGS_AND_REMOTE_CONTROL",
        "Cài Đặt & Hộp Thoại Điều Khiển Từ Xa",
        "Mở tab Cài đặt (TAB=4), xác nhận nhóm Kết nối từ xa và mục Điều khiển "
        "bằng điện thoại, bấm mở hộp thoại ghép nối QR/PIN.",
        max_steps=10, min_steps=3,
        required_activity="MainActivity",
        required_texts=["điều khiển từ xa"],
        needs_dialog=True,
        goto_texts=["Điều khiển bằng điện thoại"],
        target_desc="hộp thoại Điều khiển từ xa đang mở từ màn Cài đặt với nút Bật/Tắt kết nối và khung QR",
        tab=4,
    ),
    MissionSpec(
        "MISSION_SEARCH_AND_SETTINGS_FEEDBACK",
        "Tìm Kiếm (bàn phím ảo + gõ từ khóa)",
        "Tab Tìm kiếm: mở bàn phím ảo thật (OK trên ô tìm kiếm rồi gõ "
        "từ khóa qua adb input). Phần Cài đặt & Remote Control đã tách thành "
        "MISSION_SETTINGS_AND_REMOTE_CONTROL riêng.",
        max_steps=10, min_steps=4,
        required_activity="MainActivity",
        required_texts=["tìm kiếm"],
        target_desc="tab Tìm kiếm với ô nhập từ khóa đang hiển thị",
        tab=3, needs_keyboard=True,
    ),
    MissionSpec(
        "MISSION_DPAD_CHAOS_STRESS_AND_RECOVERY",
        "Stress Chaos D-pad & Đo RAM PSS",
        "Nhồi phím 4 hướng liên tục: không crash, không văng app, focus tự phục hồi.",
        max_steps=6, min_steps=6, kind="stress",
        target_desc="app còn foreground sau chuỗi phím D-pad ngẫu nhiên",
    ),
]


def get_missions(quick=False, only=None):
    """Trả list MissionSpec. quick: giữ 6 mission trọng tâm (QUICK_KEEP)."""
    ms = list(ALL_MISSIONS)
    if only:
        keep = set(only)
        ms = [m for m in ms if m.name in keep]
    if quick:
        ms = [m for m in ms if m.name in QUICK_KEEP]
        for m in ms:
            m.max_steps = min(int(m.max_steps), 4 if m.name != "MISSION_PLAYER_SETTINGS_DIALOG" else 6)
    return ms
