# SDK 1.9.1 上线核对

发布正文和 ZIP 内的 `RELEASE_NOTES.md` 都来自 [同一份变更说明](../ladder_sdk/RELEASE_NOTES.md)。从 1.8 升级时请连同 1.9 的变更一起看。原有标签和附件保持原样。

## 单席消息的生命周期

训练前，先按玩家划分对局消息。读完整局时调用一次 `public_messages(records)`。流式读取时，每局、每席各创建一个 `SeatHistory`，跨多次决策继续使用。先归一化，再给决策消息标注回复。只有原始单席消息需要这一步。`open_seat` 收到的消息已经处理过，直接交给模型即可。

例如，一张牌先回到主卡组，几次操作后发生展示、洗牌、加手和再次洗牌。第一次洗牌会让已知位置失效，必须保留。若在每次提问时重新建立历史，程序会忘记之前的回牌，把这次洗牌当成重复通知。两种入口应产生相同的事件顺序。

```python
from ladder_sdk import SeatHistory, public_messages

def from_chunks(chunks):
    history = SeatHistory()
    for chunk in chunks:
        for msg, body in chunk:
            yield from history.feed(msg, body)
    yield from history.finish()

# chunks 是可重复遍历的一局单席消息，包含提问和终局。
assert list(from_chunks(chunks)) == list(public_messages(
    pair for chunk in chunks for pair in chunk
))
```

## 复核候选包

1. 在干净的提交上运行完整单测。再执行 `python tools/build_sdk.py dist/Agent-Ladder-SDK-1.9.1.zip`。将包内文件与 `MANIFEST.json` 逐一核对，排除模型、私有对局、客户端文件和账号资料。
2. 从测试服下载 `/files/sdk.zip`，对比完整 ZIP 的 SHA-256。使用下载包在隔离目录安装，验证包版本、使用说明、示例回放和合法动作。测试服与正式服的服务端口、账号和赛季分开。
3. 用自己的模型连接测试服，只匹配非计分陪练，分别核验 MD 和 OCG。逐场检查两个先后手、终局原因、录像和断线记录。把可以复现的问题单独保留，修复后重新验证原输入。
4. 对比模型实际收到的消息、离线投影和每次回复。最后一次回复后，若本席没有可选操作，SDK 不会再调用 `answer`。用原始单席记录与离线投影单独核对这段事件，直到胜负消息。额外检查无序展示、随机选择、错过时点、手牌和主卡组混合展示及未知转移。对局能结束并不能证明所有消息语义一致。
5. 发布时用测试过的 ZIP 作为天梯下载和 GitHub 同版本附件。GitHub 附件可用后再更新 DuelFrame 的固定依赖地址和散列。上线前备份，等在打的比赛结束，保留管理员原来的暂停状态。核对两套服务版本和管理页，确认原有客户端仍可接入。
