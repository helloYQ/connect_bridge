# D18i适配串口仪器SCPI协议 - 最终稳定版
# 串口参数：9600,7位数据,1停止位,奇校验
# 指令：*IDN 查询ID | KRDG? 0 查询8通道数据

import serial
import time

# ====================== 请修改这里 ======================
SERIAL_PORT = "COM4"       # 仪器串口号
# =======================================================

BAUDRATE = 9600
TIMEOUT = 2

def connect_instrument():
    try:
        ser = serial.Serial(
            port=SERIAL_PORT,
            baudrate=BAUDRATE,
            bytesize=serial.SEVENBITS,   # 7位数据位
            stopbits=serial.STOPBITS_ONE,
            parity=serial.PARITY_ODD,     # 奇校验
            timeout=TIMEOUT
        )
        print(f"串口 {SERIAL_PORT} 连接成功")
        time.sleep(0.5)
        return ser
    except Exception as e:
        print(f"连接失败: {e}")
        return None

def send_cmd(ser, cmd):
    """发送SCPI指令并返回结果（替代 query 功能）"""
    try:
        ser.flushInput()  # 清空缓冲区
        ser.write((cmd + "\r\n").encode("utf-8"))
        time.sleep(0.3)
        return ser.read_all().decode("utf-8").strip()
    except:
        return ""

def main():
    ser = connect_instrument()
    if not ser:
        return

    try:
        # 1. 查询仪器ID
        idn = send_cmd(ser, "*IDN?")  # 大部分仪器必须带 ?
        print(f"仪器ID: {idn}")

        # 2. 查询8通道数据 "KRDG? 0" 为读取所有通道的K值
        try:
            while True:
                data = send_cmd(ser, "KRDG? 0")
                print(f"原始数据: {data}")

                # 3. 解析并打印8通道
                strings = data.split(",")  # 按逗号分隔
                if len(strings) >= 8:
                    values = [float(strs.strip()) for strs in strings]
                    print("=== 8通道数据 ===")
                    for i in range(8):
                        print(f"通道 {i+1}: {values[i]}")

                time.sleep(1)  # 每隔1秒循环执行

        except KeyboardInterrupt:
            ser.close()
            print("用户中断程序")
            
    except Exception as e:
        ser.close()
        print(f"发生错误: {e}")

    finally:
        ser.close()
        print("串口已关闭")

if __name__ == "__main__":
    main()
