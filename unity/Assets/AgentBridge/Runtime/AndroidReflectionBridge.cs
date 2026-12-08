#if UNITY_ANDROID && DEVELOPMENT_BUILD && !UNITY_EDITOR
using System;
using System.Collections;
using System.IO;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEngine;

namespace AgentBridgeRuntime
{
    // Opt-in development-player endpoint. The enabled marker is in app-private storage.
    public sealed class AndroidReflectionBridge : MonoBehaviour
    {
        private const string Channel = "agentbridge";
        private string directory;
        private string session;
        private int sequence;
        private float nextPoll;
        private bool busy;

        [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
        private static void Initialize() { Attach(); }

        public static void Attach()
        {
            if (!Debug.isDebugBuild || FindObjectOfType<AndroidReflectionBridge>() != null) return;
            try
            {
                using (var player = new AndroidJavaClass("com.unity3d.player.UnityPlayer"))
                using (var activity = player.GetStatic<AndroidJavaObject>("currentActivity"))
                using (var files = activity.Call<AndroidJavaObject>("getFilesDir"))
                {
                    string path = Path.Combine(files.Call<string>("getAbsolutePath"), Channel);
                    if (!File.Exists(Path.Combine(path, "enabled"))) return;
                    var host = new GameObject("UnityAgentBridgeRuntime");
                    DontDestroyOnLoad(host);
                    var bridge = host.AddComponent<AndroidReflectionBridge>();
                    bridge.directory = path;
                    bridge.session = Guid.NewGuid().ToString("N");
                    ReflectionChain.Initialize();
                }
            }
            catch (Exception error) { Debug.LogWarning("[AgentBridge] Initialization failed: " + error.Message); }
        }

        private void Update()
        {
            if (busy || Time.realtimeSinceStartup < nextPoll) return;
            nextPoll = Time.realtimeSinceStartup + .1f;
            string path = Path.Combine(directory, "command.json");
            if (!File.Exists(path)) return;
            try
            {
                var request = JObject.Parse(File.ReadAllText(path));
                File.Delete(path);
                string id = (string)request["id"];
                if (Guid.TryParseExact(id, "N", out _) && !string.IsNullOrEmpty((string)request["action"]))
                    StartCoroutine(Execute(request));
            }
            catch (Exception error) { Debug.LogWarning("[AgentBridge] Command read failed: " + error.Message); }
        }

        private IEnumerator Execute(JObject request)
        {
            busy = true;
            string id = (string)request["id"];
            string action = (string)request["action"];
            var result = new JObject { ["id"] = id, ["action"] = action, ["ok"] = true };
            if (action == "describe")
                result["capabilities"] = new JArray("reflect_chain", "attach_event", "scene.loaded");
            else if (action == "attach_event")
            {
                bool attached = false;
                try { attached = ReflectionChain.AttachEvent((string)request["type"], (string)request["eventName"]); }
                catch (Exception error) { result["error"] = error.Message; }
                result["ok"] = attached;
                if (!attached && result["error"] == null) result["error"] = "event not found or has an incompatible signature";
            }
            else if (action == "reflect_chain")
            {
                JObject chain = null;
                yield return ReflectionChain.Run(request, value => chain = value);
                result["chain"] = chain;
                result["ok"] = (bool?)chain?["ok"] == true;
                if ((bool)result["ok"] == false) result["error"] = (string)chain?["error"] ?? "chain failed";
            }
            else
            {
                result["ok"] = false;
                result["error"] = "unknown action";
            }
            try
            {
                string path = Path.Combine(directory, id + ".json");
                File.WriteAllText(path + ".tmp", result.ToString(Formatting.None));
                File.Move(path + ".tmp", path);
                using (var log = new AndroidJavaClass("android.util.Log"))
                {
                    var notification = new JObject { ["protocol"] = 1, ["package"] = Application.identifier, ["channel"] = Channel,
                        ["session"] = session, ["sequence"] = ++sequence, ["type"] = "response", ["id"] = id };
                    log.CallStatic<int>("i", "UnityAgentBridge", notification.ToString(Formatting.None));
                }
            }
            catch (Exception error) { Debug.LogWarning("[AgentBridge] Response failed: " + error.Message); }
            finally { busy = false; }
        }
    }
}
#endif
