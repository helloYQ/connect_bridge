import pyvisa
import time

# 定义 VISA 资源字符串，需根据实际设备调整
visa_resource = 'USB0::0x0483::0x5740::ADP3425490002::INSTR'


def create_visa_client(resource, timeout=5000):
    """
    Windows + USB 仪器推荐使用 NI-VISA 后端。
    """
    rm = pyvisa.ResourceManager()  # 默认优先使用 NI-VISA / IVI-VISA 后端

    print("识别到的 VISA 资源：")
    print(rm.list_resources())

    client = rm.open_resource(resource)
    client.timeout = timeout
    return client


def test_connection(client):
    response = client.query('*IDN?')
    print(f"设备ID: {response.strip()}")


def set_output(client, channel, voltage, current):
    client.write(f':INSTrument:NSELect {channel}')
    client.write(f':SOURce{channel}:VOLTage {voltage}')
    client.write(f':SOURce{channel}:CURRent {current}')
    print(f"通道 {channel} 设置为 {voltage} V, {current} A")
    

def read_output(client, channel):
    voltage = float(client.query(f':MEASure:VOLTage? CH{channel}'))
    current = float(client.query(f':MEASure:CURRent? CH{channel}'))
    print(f"通道 {channel} 当前电压: {voltage} V, 电流: {current} A")


def main():
    client = None

    try:
        # 创建 VISA 客户端并设置超时时间
        client = create_visa_client(visa_resource, timeout=5000)

        # 测试连接并查询设备ID
        test_connection(client)

        channel = 1  # 选择通道1/2/3
        
        # 开启输出
        client.write(f':OUTPut:STATe CH{channel}, ON')
        print(f"通道 {channel} 已开启输出")
        
        # 设置输出电压值和输出电流上限值
        set_output(client, channel, 2.0, 1.0)
        time.sleep(2)

        try:
            # 读取并打印当前实际输出电压值和输出电流值
            while True:
                read_output(client, channel)
                time.sleep(1)
        except KeyboardInterrupt:
            # 用户中断，关闭输出
            client.write(f':OUTPut:STATe CH{channel}, OFF')
            print("用户中断，已关闭输出")
            

    except Exception as e:
        client.write(f':OUTPut:STATe CH{channel}, OFF')
        print(f"发生错误: {e}, 已关闭输出")

    finally:
        if client is not None:
            client.write(f':OUTPut:STATe CH{channel}, OFF')
            client.close()
            print("VISA连接已关闭，已关闭输出")


if __name__ == "__main__":
    main()