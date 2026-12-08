using Newtonsoft.Json.Linq;
namespace AgentBridge
{
    public static class ReflectionActions
    {
        [BridgeAction("reflect_chain_start")]
        public static JObject StartChain(string request) => AgentBridgeReflection.ReflectionChainRunner.Start(request);

        [BridgeAction("reflect_chain_cancel")]
        public static JObject CancelChain(string id) => AgentBridgeReflection.ReflectionChainRunner.Cancel(id);

        [BridgeAction("reflect_chain_status")]
        public static JObject ChainStatus(string id) => AgentBridgeReflection.ReflectionChainRunner.Status(id);

        [BridgeAction("reflect_events")]
        public static JObject Events(long after = 0, string name = "", string key = "") => AgentBridgeReflection.ReflectionEvents.Read(after, name, key);

        [BridgeAction("reflect_event_attach")]
        public static JObject AttachEvent(string type, string eventName) => new JObject { ["attached"] = AgentBridgeReflection.ReflectionEvents.Attach(type, eventName) };

        [BridgeAction("reflect_chain")]
        public static JObject ReflectChain(string request) => AgentBridgeReflection.ReflectionInvoker.ExecuteChain(request);

        [BridgeAction("reflect")]
        public static JObject Reflect(string type, string member, string operation = "call", string parameters = "[]", string parameterTypes = "[]", string singleton = "", string scenePath = "", int instanceId = 0)
        {
            return AgentBridgeReflection.ReflectionInvoker.Execute(type, member, operation, parameters, parameterTypes, singleton, scenePath, instanceId);
        }
    }
}
