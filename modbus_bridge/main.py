import time
import json
import os
import threading
import paho.mqtt.client as mqtt
import uuid
from pymodbus import FramerType
from pymodbus.client import ModbusSerialClient
from flask import Flask, jsonify, render_template, request, redirect, url_for


def _to_int(value, lo=None, hi=None):
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    if lo is not None and v < lo:
        return None
    if hi is not None and v > hi:
        return None
    return v


def _to_float(value, gt=None):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if gt is not None and v <= gt:
        return None
    return v


app = Flask(__name__)
mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, "modbus_bridge")

from werkzeug.middleware.proxy_fix import ProxyFix

# === INGRESS FIX ===
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

class IngressFix:
    """Middleware: подставляет X-Ingress-Path в Location-заголовки редиректов."""
    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        ingress_path = environ.get("HTTP_X_INGRESS_PATH", "")
        def fixed_start_response(status, headers, exc_info=None):
            if ingress_path:
                new_headers = []
                for k, v in headers:
                    if k.lower() == "location" and v.startswith("/"):
                        v = ingress_path + v
                    new_headers.append((k, v))
                headers = new_headers
            return start_response(status, headers, exc_info)
        return self.wsgi_app(environ, fixed_start_response)

app.wsgi_app = IngressFix(app.wsgi_app)


@app.context_processor
def inject_ingress_path():
    from flask import request
    return {"ingress_path": request.headers.get("X-Ingress-Path", "")}


# === КОНФИГУРАЦИЯ ===
if os.path.isdir("/data"):
    SCRIPT_DIR = "/data"
else:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")
config_lock = threading.Lock()

default_config = {
    "modbus": {
        "port": os.environ.get("MODBUS_PORT", "/dev/ttyUSB0"),
        "baudrate": int(os.environ.get("BAUDRATE", 9600)),
        "parity": "N",
        "stopbits": 1,
        "timeout": 2,
        "poll_interval": 5
    },
    "sensors": []
}


def load_config():
    with config_lock:
        if not os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(default_config, f, indent=4, ensure_ascii=False)
            return default_config
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)


def save_config(config):
    with config_lock:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=4, ensure_ascii=False)


# === FLASK МАРШРУТЫ ===
@app.route("/")
def index():
    config = load_config()
    sensors = config.get("sensors", [])
    return render_template("index.html", sensors=sensors, config=config)


@app.route("/hello")
def hello():
    return jsonify({"message": "Hello, World!"})


@app.route("/add", methods=["POST"])
def add_sensor():
    name = request.form.get("name", "").strip()
    slave_id = _to_int(request.form.get("slave_id"), 1, 247)
    temp_register = _to_int(request.form.get("temp_register"), 0, 65535)
    hum_register = _to_int(request.form.get("hum_register"), 0, 65535)
    register_type = request.form.get("register_type", "holding")
    scale = _to_float(request.form.get("scale"), gt=0)
    if None in (slave_id, temp_register, hum_register, scale) or not name:
        return "Некорректные данные датчика", 400

    config = load_config()
    for s in config["sensors"]:
        if (s["slave_id"] == slave_id and s["temp_register"] == temp_register and s["hum_register"] == hum_register):
            return "Такой датчик уже есть", 409
    
    config["sensors"].append({
        "id": str(uuid.uuid4()),
        "name": name,
        "slave_id": slave_id,
        "temp_register": temp_register,
        "hum_register": hum_register,
        "register_type": register_type,
        "scale": scale,
        "enabled": True,
    })
    save_config(config)
    return redirect(url_for("index"))


@app.route("/delete", methods=["POST"])
def delete_sensor():
    sensor_id = request.form.get("sensor_id", "").strip()
    if not sensor_id:
        return "Нет sensor_id", 400
    config = load_config()
    sensor = next((s for s in config["sensors"] if s["id"] == sensor_id), None)
    if not sensor:
        return "Датчик не найден", 404
    clear_mqtt_discovery(mqtt_client, sensor)
    config["sensors"] = [s for s in config["sensors"] if s["id"] != sensor_id]
    save_config(config)
    return redirect(url_for("index"))


@app.route("/settings", methods=["POST"])
def update_settings():
    config = load_config()
    port = request.form.get("port", "").strip()
    baudrate = _to_int(request.form.get("baudrate"), 1200, 115200)
    parity = request.form.get("parity", "N").strip()
    stopbits = _to_int(request.form.get("stopbits"), 1, 2)
    timeout = _to_int(request.form.get("timeout"), 1, 30)
    poll_interval = _to_int(request.form.get("poll_interval"), 1, 3600)
    if None in (baudrate, stopbits, timeout, poll_interval) or not port:
        return "Некорректные настройки Modbus", 400
    config["modbus"] = {
        "port": port,
        "baudrate": baudrate,
        "parity": parity,
        "stopbits": stopbits,
        "timeout": timeout,
        "poll_interval": poll_interval,
    }
    save_config(config)
    return redirect(url_for("index"))


@app.route("/edit/<sensor_id>", methods=["GET", "POST"])
def edit_sensor(sensor_id):
    config = load_config()
    sensor = next((s for s in config["sensors"] if s["id"] == sensor_id), None)
    if not sensor:
        return "Датчик не найден", 404
    if request.method == "POST":
        for i, s in enumerate(config["sensors"]):
            if s["id"] == sensor_id:
                config["sensors"][i] = {
                    "id": sensor_id,
                    "name": request.form.get("name", "").strip(),
                    "slave_id": _to_int(request.form.get("slave_id"), 1, 247),
                    "temp_register": _to_int(request.form.get("temp_register"), 0, 65535),
                    "hum_register": _to_int(request.form.get("hum_register"), 0, 65535),
                    "register_type": request.form.get("register_type", "holding"),
                    "scale": _to_float(request.form.get("scale"), gt=0),
                    "enabled": s.get("enabled", True),
                }
                break
        save_config(config)
        return redirect(url_for("index"))
    return render_template("edit.html", sensor=sensor)


# === MQTT DISCOVERY ===
def setup_mqtt_discovery(mqtt_client, config):
    for sensor in config["sensors"]:
        if not sensor["enabled"]:
            continue

        slave_id = sensor["slave_id"]
        name = sensor["name"]

        # Температура
        temp_config = {
            "name": f"{name} (температура)",
            "device_class": "temperature",
            "unit_of_measurement": "°C",
            "state_topic": f"homeassistant/sensor/sensor{slave_id}_temp/state",
            "unique_id": f"rs485_sensor{slave_id}_temp",
            "availability_topic": f"homeassistant/sensor/sensor{slave_id}/availability"
        }
        mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}_temp/config", json.dumps(temp_config), retain=True)

        # Влажность
        hum_config = {
            "name": f"{name} (влажность)",
            "device_class": "humidity",
            "unit_of_measurement": "%",
            "state_topic": f"homeassistant/sensor/sensor{slave_id}_hum/state",
            "unique_id": f"rs485_sensor{slave_id}_hum",
            "availability_topic": f"homeassistant/sensor/sensor{slave_id}/availability"
        }
        mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}_hum/config", json.dumps(hum_config), retain=True)

        # Публикуем начальный статус
        mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}/availability", "online", retain=True)


def clear_mqtt_discovery(mqtt_client, sensor):
    slave_id = sensor["slave_id"]
    mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}_temp/config", "", retain=True)
    mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}_hum/config", "", retain=True)


# === MQTT КОЛБЭКИ ===
def on_message(client, userdata, msg):
    if msg.topic == "modbus_bridge/config":
        try:
            new_config = json.loads(msg.payload.decode())
            print("MQTT: Получена новая конфигурация. Сохраняем...")
            save_config(new_config)
            userdata["config_updated"] = True
        except Exception as e:
            print(f"MQTT: Ошибка парсинга конфига: {e}")


def on_connect(client, userdata, flags, rc):
    if rc == 0:
        print("MQTT: подключено")
        client.subscribe("modbus_bridge/config")
    else:
        print(f"MQTT: ошибка подключения, код {rc}")


def on_disconnect(client, userdata, rc):
    global mqtt_needs_reconnect
    if rc == 0:
        print("MQTT: отключено (плановое)")
    else:
        print(f"MQTT: отключено, код {rc}")
    mqtt_needs_reconnect = True


mqtt_needs_reconnect = False


def _mqtt_reconnect():
    try:
        mqtt_client.reconnect()
        print("MQTT: переподключено")
        return True
    except Exception as e:
        print(f"MQTT: переподключение не удалось: {e}")
        return False


# === MODBUS + MQTT ЦИКЛ ===
def modbus_loop():
    global mqtt_needs_reconnect
    print("Modbus-цикл запускается...")

    HA_OPTIONS = {}
    if os.path.exists("/data/options.json"):
        with open("/data/options.json", "r") as f:
            HA_OPTIONS = json.load(f)

    MQTT_HOST = HA_OPTIONS.get("mqtt_host", os.environ.get("MQTT_HOST", "core-mosquitto"))
    MQTT_PORT = int(HA_OPTIONS.get("mqtt_port", os.environ.get("MQTT_PORT", 1883)))
    MQTT_USER = HA_OPTIONS.get("mqtt_user", os.environ.get("MQTT_USER", ""))
    MQTT_PASS = HA_OPTIONS.get("mqtt_password", os.environ.get("MQTT_PASSWORD", ""))

    config = load_config()

    mqtt_client.on_connect = on_connect
    mqtt_client.on_disconnect = on_disconnect
    mqtt_client.on_message = on_message
    
    userdata = {"config_updated": False}
    mqtt_client.user_data_set(userdata)

    if MQTT_USER:
        mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)
    try:
        mqtt_client.connect(MQTT_HOST, MQTT_PORT, 60)
        mqtt_client.loop_start()
    except Exception as e:
        print(f"MQTT: ошибка подключения: {e}")

    setup_mqtt_discovery(mqtt_client, config)

    last_config_hash = None
    modbus_client = None
    
    # Инициализация счетчика ошибок ДО цикла
    error_counts = {}

    try:
        while True:
            # Проверка: пришел ли новый конфиг по MQTT
            if userdata.get("config_updated"):
                print("Перезагрузка конфига из MQTT...")
                config = load_config()
                setup_mqtt_discovery(mqtt_client, config)
                error_counts = {} # Сбрасываем счетчики при смене конфига
                userdata["config_updated"] = False

            if mqtt_needs_reconnect:
                if _mqtt_reconnect():
                    mqtt_needs_reconnect = False
                    setup_mqtt_discovery(mqtt_client, config)

            modbus_cfg = config["modbus"]
            
            try:
                is_open = modbus_client is not None and modbus_client.is_socket_open()
            except Exception:
                is_open = False
            need_reconnect = (
                not is_open
                or getattr(modbus_client, "port", None) != modbus_cfg["port"]
                or getattr(modbus_client, "baudrate", None) != modbus_cfg["baudrate"]
            )
            if need_reconnect:
                if modbus_client is not None:
                    try:
                        modbus_client.close()
                    except Exception:
                        pass
                modbus_client = ModbusSerialClient(
                    port=modbus_cfg["port"],
                    framer=FramerType.RTU,
                    baudrate=modbus_cfg["baudrate"],
                    parity=modbus_cfg["parity"],
                    stopbits=modbus_cfg["stopbits"],
                    bytesize=8,
                    timeout=modbus_cfg["timeout"],
                )
                try:
                    if modbus_client.connect():
                        print("Modbus: подключено")
                    else:
                        print("Modbus: не удалось открыть порт — повторю через 5 с")
                        modbus_client = None
                        time.sleep(5)
                        continue
                except Exception as e:
                    print(f"Modbus: ошибка подключения: {e}")
                    modbus_client = None
                    time.sleep(5)
                    continue

            config = load_config()
            config_hash = json.dumps(config, sort_keys=True)
            if config_hash != last_config_hash:
                print("Конфиг изменился — обновляем discovery")
                setup_mqtt_discovery(mqtt_client, config)
                last_config_hash = config_hash

            for sensor in config["sensors"]:
                if not sensor["enabled"]:
                    clear_mqtt_discovery(mqtt_client, sensor)
                    continue
                if modbus_client is None:
                    break  # соединение умерло, выйдем — переподключимся в начале цикла

                slave_id = sensor["slave_id"]
                temp_reg = sensor["temp_register"]
                hum_reg = sensor["hum_register"]
                scale = sensor["scale"]
                name = sensor["name"]
                reg_type = sensor["register_type"]

                try:
                    if reg_type == "holding":
                        result_temp = modbus_client.read_holding_registers(address=temp_reg, count=1, device_id=slave_id)
                        result_hum = modbus_client.read_holding_registers(address=hum_reg, count=1, device_id=slave_id)
                    else:
                        result_temp = modbus_client.read_input_registers(address=temp_reg, count=1, device_id=slave_id)
                        result_hum = modbus_client.read_input_registers(address=hum_reg, count=1, device_id=slave_id)
                except Exception as e:
                    print(f"{name}: ошибка чтения: {e} — закрываю клиента для реконнекта")
                    try:
                        modbus_client.close()
                    except Exception:
                        pass
                    modbus_client = None
                    continue

                sensor_key = sensor.get("id", str(slave_id))
                if sensor_key not in error_counts:
                    error_counts[sensor_key] = 0

                if result_temp.isError() or result_hum.isError():
                    error_counts[sensor_key] += 1
                    if error_counts[sensor_key] >= 3:
                        print(f"{name}: Датчик недоступен (3 ошибки). Статус: offline")
                        mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}/availability", "offline", retain=True)
                else:
                    if error_counts[sensor_key] > 0:
                        print(f"{name}: Связь восстановлена.")
                        error_counts[sensor_key] = 0
                        mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}/availability", "online", retain=True)

                if not result_temp.isError():
                    temp = result_temp.registers[0] * scale
                    mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}_temp/state", str(temp), retain=True)
                else:
                    print(f"{name}: Ошибка чтения температуры: {result_temp}")

                if not result_hum.isError():
                    hum = result_hum.registers[0] * scale
                    mqtt_client.publish(f"homeassistant/sensor/sensor{slave_id}_hum/state", str(hum), retain=True)
                else:
                    print(f"{name}: Ошибка чтения влажности: {result_hum}")

            time.sleep(config["modbus"]["poll_interval"])

    except KeyboardInterrupt:
        print("Modbus-цикл завершён")
    finally:
        if modbus_client is not None:
            try:
                modbus_client.close()
            except Exception:
                pass
        mqtt_client.loop_stop()


# === ТОЧКА ВХОДА ===
if __name__ == "__main__":
    modbus_thread = threading.Thread(target=modbus_loop, daemon=True)
    modbus_thread.start()
    print("Modbus-цикл запущен в фоне")
    print("Flask-сервер запускается...")
    app.run(host="0.0.0.0", port=8099)
