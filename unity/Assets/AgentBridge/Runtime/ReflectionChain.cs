#if DEVELOPMENT_BUILD || UNITY_EDITOR
using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEngine;
using UnityEngine.SceneManagement;

namespace AgentBridgeRuntime
{
    // Run on the Unity main thread. A project may also publish its own loading events.
    public static class ReflectionChain
    {
        private const int EventCapacity = 4096;
        private static readonly List<JObject> Events = new List<JObject>();
        private static readonly object EventLock = new object();
        private static readonly HashSet<string> Attached = new HashSet<string>(StringComparer.Ordinal);
        private static long sequence;
        private static bool initialized;

        public static void Initialize()
        {
            if (initialized) return;
            initialized = true;
            SceneManager.sceneLoaded += (scene, mode) => Publish("scene.loaded", scene.path, mode.ToString());
        }

        public static void Publish(string name, string key, string detail)
        {
            lock (EventLock)
            {
                Events.Add(new JObject { ["sequence"] = ++sequence, ["name"] = name, ["key"] = key ?? "", ["detail"] = detail ?? "" });
                if (Events.Count > EventCapacity) Events.RemoveAt(0);
            }
        }

        public static bool AttachEvent(string typeName, string eventName)
        {
            string identity = typeName + "." + eventName;
            if (Attached.Contains(identity)) return true;
            var types = AppDomain.CurrentDomain.GetAssemblies().Select(a => a.GetType(typeName, false)).Where(t => t != null).Distinct().ToArray();
            if (types.Length != 1) return false;
            var evt = types[0].GetEvent(eventName, BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static);
            if (evt == null || evt.EventHandlerType != typeof(Action<string, string, string>)) return false;
            evt.AddEventHandler(null, (Action<string, string, string>)Publish);
            Attached.Add(identity);
            return true;
        }

        public static IEnumerator Run(JObject request, Action<JObject> completed)
        {
            Initialize();
            var steps = request?["steps"] as JArray;
            var results = new JArray();
            var refs = new Dictionary<string, object>(StringComparer.Ordinal);
            long cursor;
            lock (EventLock) cursor = sequence;
            if (steps == null || steps.Count == 0 || steps.Count > 256)
            {
                completed(new JObject { ["ok"] = false, ["error"] = "steps must contain 1 to 256 entries", ["steps"] = results });
                yield break;
            }
            for (int i = 0; i < steps.Count; i++)
            {
                JObject step = steps[i] as JObject;
                JObject wait = step?["waitFor"] as JObject;
                JObject waitEvent = step?["waitForEvent"] as JObject;
                float started = Time.realtimeSinceStartup;
                bool done = false;
                while (!done)
                {
                    string error = null;
                    try
                    {
                        if (step == null) throw new ArgumentException("step must be an object");
                        if (wait != null && waitEvent != null) throw new ArgumentException("choose one wait operation");
                        if (wait != null || waitEvent != null)
                        {
                            double timeout = (double?)step["timeoutSeconds"] ?? 30;
                            if (double.IsNaN(timeout) || double.IsInfinity(timeout) || timeout <= 0 || timeout > 3600)
                                throw new ArgumentException("timeoutSeconds must be between 0 and 3600");
                            if (waitEvent != null)
                            {
                                string name = (string)waitEvent["name"];
                                string key = (string)waitEvent["key"];
                                string failure = (string)waitEvent["failureName"];
                                if (string.IsNullOrEmpty(name)) throw new ArgumentException("waitForEvent name is required");
                                JObject found;
                                lock (EventLock)
                                {
                                    if (Events.Count > 0 && cursor < (long)Events[0]["sequence"] - 1) throw new InvalidOperationException("event history expired");
                                    found = Events.FirstOrDefault(e => (long)e["sequence"] > cursor &&
                                        ((string)e["name"] == name || (!string.IsNullOrEmpty(failure) && (string)e["name"] == failure)) &&
                                        (string.IsNullOrEmpty(key) || (string)e["key"] == key));
                                }
                                if (found != null)
                                {
                                    cursor = (long)found["sequence"];
                                    if ((string)found["name"] == failure) throw new InvalidOperationException("failure event: " + found);
                                    results.Add(new JObject { ["index"] = i + 1, ["event"] = found.DeepClone() });
                                    done = true;
                                }
                            }
                            else
                            {
                                if (((string)wait["operation"] ?? "get") != "get") throw new ArgumentException("waitFor supports get operations");
                                var read = (JObject)wait.DeepClone();
                                read["operation"] = "get";
                                object value = ReflectionInvoker.ExecuteOne(read, refs);
                                done = (bool?)wait["notNull"] == true ? value != null : JToken.DeepEquals(ReflectionInvoker.Describe(value), wait["equals"] ?? JValue.CreateNull());
                                if (done) results.Add(new JObject { ["index"] = i + 1, ["result"] = ReflectionInvoker.Describe(value) });
                            }
                            if (!done && Time.realtimeSinceStartup - started >= timeout) throw new TimeoutException("wait timed out");
                        }
                        else
                        {
                            object value = ReflectionInvoker.ExecuteOne(step, refs);
                            results.Add(new JObject { ["index"] = i + 1, ["result"] = ReflectionInvoker.Describe(value) });
                            done = true;
                        }
                    }
                    catch (Exception ex)
                    {
                        if (ex is TargetInvocationException invocation && invocation.InnerException != null) ex = invocation.InnerException;
                        error = ex.ToString();
                    }
                    if (error != null)
                    {
                        completed(new JObject { ["ok"] = false, ["failedStep"] = i + 1, ["error"] = error, ["steps"] = results });
                        yield break;
                    }
                    if (!done) yield return null;
                }
            }
            completed(new JObject { ["ok"] = true, ["steps"] = results });
        }
    }
}
#endif
