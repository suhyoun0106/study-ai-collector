from pynput import mouse

def on_click(x, y, button, pressed):
    # 마우스 버튼이 눌렸을 때(pressed=True)만 반응합니다.
    if pressed:
        # 버튼의 종류(Left, Right)와 클릭한 모니터 화면의 절대 좌표 출력
        print(f"마우스가 눌렸습니다! 버튼: {button}, 좌표: ({x}, {y})")

print("마우스 이벤트 감시 시작... (종료하려면 Ctrl+C)")

# 마우스의 모든 이벤트를 가로채는 리스너 스레드 가동
# with 문 블록이 살아있는 동안 무한히 감시합니다.
with mouse.Listener(on_click=on_click) as listener:
    listener.join()