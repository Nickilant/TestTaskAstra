import asyncio
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum, unique
from datetime import datetime
from typing import Optional

from coag import CoagTest, DepContainer, TestResult


logger = logging.getLogger(__name__)


ENCODING = "cp1251"
DEFAULT_TIMEOUT = 15.0
READ_BUFFER_SIZE = 255


@unique
class ControlChar(Enum):
    """Управляющие символы протокола ASTM."""
    STX = 0x02
    ETX = 0x03
    EOT = 0x04
    ENQ = 0x05
    ACK = 0x06
    LF = 0x0A
    CR = 0x0D
    NAK = 0x15

    def to_bytes(self) -> bytes:
        return bytes([self.value])

    def __str__(self) -> str:
        return f"<{self.name}>"


@unique
class RecordType(Enum):
    """Типы записей в протоколе ASTM."""
    HEADER = "H"
    ORDER = "O"
    RESULT = "R"
    TERMINATOR = "L"


@unique
class ConnectionState(Enum):
    """Состояния соединения."""
    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    READY_FOR_TRANSFER = "ready_for_transfer"


TEST_PARAMETER_MAPPING: dict[CoagTest, dict[str, tuple[str, str, str]]] = {
    CoagTest.PT: {
        "Время": ("PT", "{:.1f}", "с"),
        "ПТИ": ("PTI", "{:.0f}", ""),
        "МНО": ("INR", "{:.2f}", ""),
        "По Квику": ("PT_QUICK", "{:.1f}", "%"),
    },
    CoagTest.APTT: {
        "Время": ("APTT", "{:.1f}", "с"),
    },
    CoagTest.TT: {
        "Время": ("TT", "{:.1f}", "с"),
    },
    CoagTest.FIBR: {
        "Время": ("FIBR_T", "{:.1f}", "с"),
        "Конц.": ("FIBR_C", "{:.2f}", "г/л"),
    },
    CoagTest.DDIMER: {
        "Конц.": ("DDIMER", "{:.2f}", "нг/мл"),
    },
    CoagTest.FACTOR8: {
        "Активность": ("FVIII", "{:.1f}", "%"),
    },
    CoagTest.FACTOR9: {
        "Активность": ("FIX", "{:.1f}", "%"),
    },
    CoagTest.ANTITR: {
        "Активность": ("ATIII", "{:.1f}", "%"),
    },
}


class LISError(Exception):
    """Базовое исключение для ошибок ЛИС."""
    pass


class LISConnectionError(LISError):
    """Ошибка соединения с ЛИС."""
    pass


class LISProtocolError(LISError):
    """Ошибка протокола ASTM."""
    pass


class LISTimeoutError(LISError):
    """Таймаут при взаимодействии с ЛИС."""
    pass


@dataclass(frozen=True)
class LISResult:
    """Результат в формате ЛИС."""
    code: str
    value: str
    units: str


@dataclass(frozen=True)
class LISPackage:
    """Пакет данных для отправки в ЛИС."""
    sample_id: str
    test_type: CoagTest
    results: list[TestResult]
    timestamp: datetime


@dataclass(frozen=True)
class DeviceInfo:
    """Информация об устройстве."""
    name: str
    version: str
    serial_number: str


class ResultFormatter:
    """Преобразование результатов тестов в формат ЛИС."""

    @staticmethod
    def format_result(
            test_type: CoagTest,
            result: TestResult
    ) -> Optional[LISResult]:
        """
        Преобразовать результат теста в формат ЛИС.

        Args:
            test_type: Тип теста
            result: Результат измерения

        Returns:
            LISResult или None, если параметр не найден в маппинге
        """
        test_params = TEST_PARAMETER_MAPPING.get(test_type, {})
        param_format = test_params.get(result.parameter)

        if param_format is None:
            logger.warning(
                f"Parameter '{result.parameter}' not found in mapping "
                f"for test type {test_type.name}"
            )
            return None

        code, format_spec, units = param_format

        try:
            formatted_value = format_spec.format(result.value)
            return LISResult(code=code, value=formatted_value, units=units)
        except (ValueError, TypeError) as e:
            logger.error(
                f"Failed to format value {result.value} "
                f"with format '{format_spec}': {e}"
            )
            return None


class ASTMFrameBuilder:
    """
    Построение фреймов протокола ASTM
    """

    def __init__(self, encoding: str = ENCODING):
        self.encoding = encoding

    def build_header_frame(
            self,
            frame_num: int,
            device_info: DeviceInfo
    ) -> bytes:
        """Построить фрейм заголовка."""
        payload = (
            f"|\\^&|||{device_info.name}^{device_info.version}^"
            f"{device_info.serial_number}|||||||P|E1394-97"
        )
        return self._build_frame(frame_num, RecordType.HEADER, payload)

    def build_order_frame(
            self,
            frame_num: int,
            sample_id: str,
            timestamp: datetime
    ) -> bytes:
        """Построить фрейм заказа."""
        dt_str = timestamp.strftime("%Y%m%d%H%M%S")
        payload = f"|1|{sample_id}|||||{dt_str}"
        return self._build_frame(frame_num, RecordType.ORDER, payload)

    def build_result_frame(
            self,
            frame_num: int,
            seq_number: int,
            result: LISResult
    ) -> bytes:
        """Построить фрейм результата."""
        payload = f"|{seq_number}|^^^{result.code}|{result.value}|{result.units}"
        return self._build_frame(frame_num, RecordType.RESULT, payload)

    def build_terminator_frame(self, frame_num: int) -> bytes:
        """Построить фрейм терминатора."""
        payload = "|1|N"
        return self._build_frame(frame_num, RecordType.TERMINATOR, payload)

    def _build_frame(
            self,
            frame_num: int,
            record_type: RecordType,
            payload: str
    ) -> bytes:
        """
        Построить ASTM-фрейм.

        Структура: <STX><FN><TYPE><payload><CR><ETX><CHK><CR><LF>
        """
        frame = bytearray()


        frame.extend(ControlChar.STX.to_bytes())


        frame_num_str = str(frame_num)
        frame.extend(frame_num_str.encode(self.encoding))
        frame.extend(record_type.value.encode(self.encoding))


        payload_bytes = payload.encode(self.encoding)
        frame.extend(payload_bytes)


        frame.extend(ControlChar.CR.to_bytes())
        frame.extend(ControlChar.ETX.to_bytes())

        checksum = self._calculate_checksum(frame_num_str, payload_bytes)
        frame.extend(f"{checksum:02X}".encode(self.encoding))


        frame.extend(ControlChar.CR.to_bytes())
        frame.extend(ControlChar.LF.to_bytes())

        return bytes(frame)

    def _calculate_checksum(self, frame_num_str: str, payload: bytes) -> int:
        """
        Рассчитать контрольную сумму по нестандартному алгоритму.

        Включается:
        - Номер фрейма
        - Все байты payload (но БЕЗ типа записи, который уже не в payload)

        Не включается:
        - Тип записи (H, O, R, L)
        - Символы <CR><ETX>
        """
        total = sum(frame_num_str.encode(self.encoding))
        total += sum(payload)
        return total & 0xFF


class AsyncStreamProtocol(ABC):
    """Абстракция для асинхронного потокового соединения"""

    @abstractmethod
    async def read(self, n: int) -> bytes:
        """Прочитать до n байт."""
        pass

    @abstractmethod
    async def write(self, data: bytes) -> None:
        """Записать данные."""
        pass

    @abstractmethod
    async def close(self) -> None:
        """Закрыть соединение."""
        pass


class AsyncioStream(AsyncStreamProtocol):
    """Реализация AsyncStreamProtocol через asyncio."""

    def __init__(
            self,
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter
    ):
        self._reader = reader
        self._writer = writer

    async def read(self, n: int) -> bytes:
        return await self._reader.read(n)

    async def write(self, data: bytes) -> None:
        self._writer.write(data)
        await self._writer.drain()

    async def close(self) -> None:
        self._writer.close()
        await self._writer.wait_closed()



class ASTMConnection:
    """
    Управление соединением с ЛИС по протоколу ASTM.

    Поддерживает автоматическое управление состоянием соединения
    и отправку данных с подтверждением.
    """

    def __init__(
            self,
            host: str,
            port: int,
            timeout: float = DEFAULT_TIMEOUT,
            encoding: str = ENCODING
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.encoding = encoding

        self._frame_builder = ASTMFrameBuilder(encoding)
        self._stream: Optional[AsyncStreamProtocol] = None
        self._state = ConnectionState.DISCONNECTED
        self._frame_number = 0

    async def __aenter__(self):
        """Context manager: установить соединение."""
        await self.establish()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Context manager: закрыть соединение."""
        await self.close()

    async def establish(self) -> None:
        """
        Установить соединение с ЛИС.

        Raises:
            LISConnectionError: Если не удалось установить соединение
            LISTimeoutError: Если истек таймаут
        """
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=self.timeout
            )
            self._stream = AsyncioStream(reader, writer)
            self._state = ConnectionState.CONNECTED

            logger.info(f"Connected to LIS at {self.host}:{self.port}")

            await self._send_control_char(ControlChar.ENQ)
            response = await self._read_with_timeout()

            if not response or response[0] != ControlChar.ACK.value:
                raise LISProtocolError(
                    f"Expected ACK after ENQ, got: {response!r}"
                )

            self._state = ConnectionState.READY_FOR_TRANSFER
            self._frame_number = 1

            logger.info("Connection established, ready for transfer")

        except asyncio.TimeoutError:
            raise LISTimeoutError(
                f"Timeout while connecting to {self.host}:{self.port}"
            )
        except OSError as e:
            raise LISConnectionError(
                f"Failed to connect to {self.host}:{self.port}: {e}"
            )

    async def send_header(self, device_info: DeviceInfo) -> None:
        """Отправить фрейм заголовка."""
        frame = self._frame_builder.build_header_frame(
            self._frame_number,
            device_info
        )
        await self._send_frame_with_ack(frame, "Header")

    async def send_order(self, sample_id: str, timestamp: datetime) -> None:
        """Отправить фрейм заказа."""
        frame = self._frame_builder.build_order_frame(
            self._frame_number,
            sample_id,
            timestamp
        )
        await self._send_frame_with_ack(frame, "Order")

    async def send_result(self, seq_number: int, result: LISResult) -> None:
        """Отправить фрейм результата."""
        frame = self._frame_builder.build_result_frame(
            self._frame_number,
            seq_number,
            result
        )
        await self._send_frame_with_ack(frame, f"Result #{seq_number}")

    async def send_terminator(self) -> None:
        """Отправить фрейм терминатора."""
        frame = self._frame_builder.build_terminator_frame(self._frame_number)
        await self._send_frame_with_ack(frame, "Terminator")

    async def close(self) -> None:
        """Закрыть соединение."""
        if self._state == ConnectionState.DISCONNECTED:
            return

        try:
            if self._state == ConnectionState.READY_FOR_TRANSFER:
                await self._send_control_char(ControlChar.EOT)
                logger.debug("Sent EOT")

            if self._stream:
                await self._stream.close()
                self._stream = None

            logger.info("Connection closed")

        finally:
            self._state = ConnectionState.DISCONNECTED
            self._frame_number = 0

    async def _send_frame_with_ack(self, frame: bytes, frame_desc: str) -> None:
        """
        Отправить фрейм и дождаться подтверждения.

        Raises:
            LISProtocolError: Если не готовы к передаче или получен NAK
            LISTimeoutError: Если истек таймаут ожидания ответа
        """
        if self._state != ConnectionState.READY_FOR_TRANSFER:
            raise LISProtocolError(
                f"Cannot send {frame_desc}: not ready for transfer"
            )

        logger.debug(f"Sending {frame_desc} frame: {self._format_frame(frame)}")

        await self._stream.write(frame)
        response = await self._read_with_timeout()

        if not response:
            raise LISProtocolError(f"No response received for {frame_desc}")

        if response[0] == ControlChar.ACK.value:
            logger.debug(f"{frame_desc} acknowledged")
            self._increment_frame_number()
        elif response[0] == ControlChar.NAK.value:
            raise LISProtocolError(f"{frame_desc} rejected with NAK")
        else:
            raise LISProtocolError(
                f"Unexpected response for {frame_desc}: {response!r}"
            )

    async def _send_control_char(self, char: ControlChar) -> None:
        """Отправить управляющий символ."""
        if not self._stream:
            raise LISConnectionError("Not connected")
        await self._stream.write(char.to_bytes())

    async def _read_with_timeout(self) -> bytes:
        """
        Прочитать ответ с таймаутом.

        Raises:
            LISTimeoutError: Если истек таймаут
        """
        if not self._stream:
            raise LISConnectionError("Not connected")

        try:
            return await asyncio.wait_for(
                self._stream.read(READ_BUFFER_SIZE),
                timeout=self.timeout
            )
        except asyncio.TimeoutError:
            raise LISTimeoutError(
                f"Timeout waiting for response (timeout={self.timeout}s)"
            )

    def _increment_frame_number(self) -> None:
        """Увеличить номер фрейма (циклически 1-7, затем 0)."""
        self._frame_number = (self._frame_number + 1) % 8

    def _format_frame(self, frame: bytes) -> str:
        """Форматировать фрейм для отладочного вывода."""
        result = []
        for byte in frame:
            try:
                char = ControlChar(byte)
                result.append(str(char))
            except ValueError:
                try:
                    result.append(frame[frame.index(byte):frame.index(byte) + 1].decode(self.encoding))
                except:
                    result.append(f"\\x{byte:02x}")
        return ''.join(result)



async def send_package_to_lis(
        package: LISPackage,
        connection: ASTMConnection,
        device_info: DeviceInfo
) -> None:
    """
    Отправить пакет результатов в ЛИС.

    Args:
        package: Пакет с результатами
        connection: Установленное соединение с ЛИС
        device_info: Информация об устройстве

    Raises:
        LISError: При ошибках протокола или соединения
    """
    formatter = ResultFormatter()

    await connection.send_header(device_info)

    await connection.send_order(package.sample_id, package.timestamp)

    result_seq = 1
    for test_result in package.results:
        lis_result = formatter.format_result(package.test_type, test_result)

        if lis_result:
            await connection.send_result(result_seq, lis_result)
            result_seq += 1
        else:
            logger.warning(
                f"Skipping result for parameter '{test_result.parameter}' "
                f"(not found in mapping or formatting failed)"
            )

    await connection.send_terminator()

    logger.info(
        f"Successfully sent package for sample {package.sample_id} "
        f"({result_seq - 1} results)"
    )


async def send_results_to_lis_loop(deps: DepContainer) -> None:
    """
    Основной цикл отправки результатов в ЛИС.

    Читает пакеты из очереди и отправляет их в ЛИС.
    При ошибках логирует их и продолжает работу.
    """
    logger.info("LIS result sender started")

    device_info = DeviceInfo(
        name="КоаТест-Авто",
        version=deps.version,
        serial_number=deps.settings.device_id
    )

    while True:
        try:
            package: LISPackage = await deps.lis_queue.get()
            logger.info(f"Received package for sample {package.sample_id}")

            try:
                host, port_str = deps.settings.lis_address.split(":", 1)
                port = int(port_str)
            except (ValueError, AttributeError) as e:
                logger.error(
                    f"Invalid LIS address format '{deps.settings.lis_address}': {e}"
                )
                continue

            try:
                async with ASTMConnection(host, port) as connection:
                    await send_package_to_lis(package, connection, device_info)

            except LISTimeoutError as e:
                logger.error(f"Timeout while sending package: {e}")
            except LISConnectionError as e:
                logger.error(f"Connection error while sending package: {e}")
            except LISProtocolError as e:
                logger.error(f"Protocol error while sending package: {e}")
            except LISError as e:
                logger.error(f"LIS error while sending package: {e}")

        except Exception as e:
            logger.exception(f"Unexpected error in LIS sender loop: {e}")