"""한 Go 송신 프로세스의 고정 Client들을 명령 ID로 병행 제어한다."""
import hashlib
import json
import queue
import subprocess
import threading
import time
from services.control.message_codec import encode_command


COMMAND_LINE_LIMIT = 262144
COMMAND_BATCH_LIMIT = 16
COMMAND_BATCH_BYTES = 262144


class MQTTFailure(Exception):
    pass


class MQTTBatchWriteFailure(MQTTFailure):
    def __init__(self, message, attempted):
        super().__init__(message)
        self.attempted = attempted


def mqtt_destination(profile):
    """복구 시 브로커와 토픽이 일치하는지 확인하는 식별값."""
    if profile is None:
        return None
    route = f"{profile['broker_url']}\n{profile.get('topic_prefix', 'sim')}"
    return hashlib.sha256(route.encode()).hexdigest()


class MQTTBridge:
    def __init__(self, worker, data, job):
        self.job=job
        self.profile=data["mqtt"]
        self.stats={}
        self.cleaned=False
        self.forced=False
        self.closed=False
        self.resources_closed=False
        self.close_acknowledged=False
        self.close_id=None
        self.sequence=0
        self.pending={}
        self.raw_supported=False
        persistent=bool(data.get("persistent"))
        self.limit=len(data["clients"]) if persistent else len(set(a["client_id"] for a in data["assignments"]))
        self.responses=queue.Queue(maxsize=self.limit+2)
        self.process=subprocess.Popen([str(worker)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL,text=True,encoding="utf-8",bufsize=1)
        self.reader=threading.Thread(target=self._read,daemon=True)
        self.reader.start()
        # 시험 실행 VIN: 토픽·본문 차량 식별자를 VIN으로 바꾸고 Worker가 vehicleId 봉투를 확인한다.
        alias=data.get("vehicle_alias") or {}
        assignments=[{"vehicle_id":alias.get(a["vehicle_id"],a["vehicle_id"]),"client_id":a["client_id"]} for a in data["assignments"]]
        start={"operation":"mqtt_stream","run_id":job.id,"mqtt":self.profile,"assignments":assignments}
        if alias:start["vehicle_envelope"]=True
        if persistent:start.update(persistent=True,clients=data["clients"])
        try:self._write(start)
        except BaseException:
            self.close(abort=True)
            raise

    def _read(self):
        try:
            while line:=self.process.stdout.readline(262145):
                if len(line.encode("utf-8"))>262144:break
                self.responses.put(json.loads(line),timeout=2)
                line=None
        except (ValueError,OSError,queue.Full):pass
        finally:
            try:self.responses.put(None,timeout=2)
            except queue.Full:pass

    def _command_line(self, command):
        raw=encode_command(command,raw=self.raw_supported)+"\n"
        cap=8388608 if command.get("operation")=="mqtt_stream" else COMMAND_LINE_LIMIT
        size=len(raw.encode())
        if size>cap:raise MQTTFailure("MQTT 명령 크기 상한을 초과했습니다.")
        return raw, size

    def _write_raw(self, raw):
        try:
            self.process.stdin.write(raw)
            self.process.stdin.flush()
        except (ValueError,OSError) as error:
            raise MQTTFailure("MQTT 세션과 통신하지 못했습니다.") from error

    def _write(self,command):
        self._write_raw(self._command_line(command)[0])

    def submit(self,command,**fields):
        if self.closed or len(self.pending)>=self.limit:raise MQTTFailure("MQTT 진행 명령 상한을 확인하세요.")
        self.sequence+=1
        identifier=self.sequence
        self._write(dict(id=identifier,command=command,**fields))
        self.pending[identifier]=time.monotonic()
        self.cleaned=False
        return identifier

    def submit_many(self, commands):
        """기존 JSON 명령 줄을 한 번에 써도 응답 ID와 진행 한도는 건별이다."""
        count = len(commands)
        if self.closed or not 1 <= count <= COMMAND_BATCH_LIMIT or len(self.pending) + count > self.limit:
            raise MQTTFailure("MQTT 진행 명령 상한을 확인하세요.")
        identifiers = list(range(self.sequence + 1, self.sequence + count + 1))
        self.sequence += count
        lines = []
        line_ids = []
        size = 0

        def send():
            # 쓰기 중 실패하면 Worker가 이미 받은 명령을 알 수 없다. 응답 ID를
            # 남겨 중단 정리에서 받을 수 있게 하고 이 묶음은 자동 재전송하지 않는다.
            now = time.monotonic()
            self.pending.update(dict.fromkeys(line_ids, now))
            self.cleaned = False
            self._write_raw("".join(lines))

        try:
            for identifier, (command, fields) in zip(identifiers, commands):
                line, line_size = self._command_line(dict(id=identifier, command=command, **fields))
                if lines and size + line_size > COMMAND_BATCH_BYTES:
                    send()
                    lines.clear()
                    line_ids.clear()
                    size = 0
                lines.append(line)
                line_ids.append(identifier)
                size += line_size
            send()
        except MQTTFailure as error:
            attempted = tuple(identifier for identifier in identifiers if identifier in self.pending)
            raise MQTTBatchWriteFailure(str(error), attempted) from error
        return identifiers

    def poll(self,wait=0,closing=False):
        try:reply=self.responses.get(timeout=wait)
        except queue.Empty:
            budget=self.profile["max_duration_seconds"]+2
            # 단조 시각 순서로 삽입하고 응답 ID만 제거하므로 첫 항목이 가장 오래됐다.
            if not closing and self.pending and time.monotonic()-next(iter(self.pending.values()))>budget:
                raise MQTTFailure("MQTT 명령 응답 제한시간을 초과했습니다.")
            return None
        if not isinstance(reply,dict):raise MQTTFailure("MQTT 세션이 최종 응답 없이 종료되었습니다.")
        if not isinstance(reply.get("stats"),dict):raise MQTTFailure("MQTT 집계 응답 형식을 확인하세요.")
        # 상세 통계가 없는 완료 응답도 누적 카운터는 즉시 반영한다.
        self.stats.update(reply["stats"])
        identifier=reply.get("id")
        if type(identifier) is not int or identifier<0 or identifier!=0 and identifier not in self.pending:
            raise MQTTFailure("MQTT 응답 ID를 확인하지 못했습니다.")
        self.pending.pop(identifier,None)
        if reply.get("closed"):
            self.closed=True
            self.cleaned=self.stats.get("active_clients")==0
            self.close_acknowledged=identifier==self.close_id and reply.get("ok") is True and not self.pending
        if not reply.get("ok") and not closing:
            raise MQTTFailure(reply.get("error","MQTT 세션 오류"))
        return reply

    def receive(self):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            reply=self.poll(.05)
            if reply is not None:
                if reply.get("id")!=0:raise MQTTFailure("MQTT 초기 응답 ID를 확인하세요.")
                capabilities=reply.get("capabilities",{})
                self.raw_supported=isinstance(capabilities,dict) and capabilities.get("raw_message") is True
                return self.stats
        raise MQTTFailure("MQTT 초기 응답을 확인하지 못했습니다.")

    def close(self,abort=False):
        if self.resources_closed:return
        try:
            if self.process.poll() is None and not self.closed:
                try:
                    if abort:self._write({"command":"stop"})
                    else:
                        self.sequence+=1
                        self.close_id=self.sequence
                        self.pending[self.sequence]=time.monotonic()
                        self._write({"id":self.sequence,"command":"close"})
                    cleanup_seconds=max(2,self.profile["timeout_ms"]/1000+3) if self.profile.get("execution_profile")=="operations" else 2
                    deadline=time.monotonic()+cleanup_seconds
                    while not self.closed and time.monotonic()<deadline:self.poll(.05,closing=True)
                except MQTTFailure:pass
            # 이미 종료했더라도 stdout에 남은 최종 집계를 읽는다.
            while not self.closed:
                try:
                    if self.poll(.05,closing=True) is None:break
                except MQTTFailure:break
            try:self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.cleaned=False;self.forced=True
                self.process.kill();self.process.wait()
        finally:
            try:self.process.stdin.close()
            except (OSError,ValueError):pass
            self.reader.join(timeout=2)
            self.process.stdout.close()
            self.cleaned=self.cleaned and not self.reader.is_alive() and not self.forced
            self.close_acknowledged=self.close_acknowledged and self.process.returncode==0 and self.cleaned
            self.resources_closed=True
