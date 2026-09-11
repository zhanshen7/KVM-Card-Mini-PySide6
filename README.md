# forkKVM-Card-Mini

⌨️🖥️🖱️

Simple KVM Console to USB

一个简单的 KVM （Keyboard Video Mouse）设备控制卡，通过上位机程序控制被控设备的屏幕和键鼠

## About

**修改自 [Jackadminx/KVM-Card-Mini](https://github.com/Jackadminx/KVM-Card-Mini)**

## 低延迟处理

- HID 设备的打开、检查、写入和关闭均由专用线程执行。连续绝对鼠标移动只保留最新位置，相对移动累计后拆包发送，按键和滚轮事件保持顺序。退出时清除待发送输入并释放键鼠，再关闭设备。
- 鼠标空闲后的首个移动立即提交，连续移动按 `config.mouse_report_freq` 合并，默认 125 Hz；旧配置值 `0` 也使用 125 Hz，不再跟随视频帧率。实际 USB 发送还受仓库固件的端点轮询间隔约束：键盘 1 ms、鼠标 10 ms，避免覆盖固件尚未转发的报告。
- 视频使用单个待显示帧槽，新帧覆盖尚未显示的旧帧，并且只排队一个 GUI 通知；直接传递 `QVideoFrame`，不逐帧转换为图片。断开时取消旧帧，`debug` 模式会记录接收、替换和提交显示的帧数。这些计数不代表屏幕实际刷新次数，也不包含采集卡和驱动内部的缓存。

硬件无关回归测试（Windows，安装 `Client/requirements.txt` 后在项目根目录执行）：

```powershell
python -m unittest discover -s tests -p test_low_latency.py -v
```

测试覆盖慢速 USB 时的界面响应、输入顺序、相对位移累计、发送间隔、重连、退出和视频帧替换。实际流畅度与端到端延迟仍需连接采集卡和被控设备测量。
