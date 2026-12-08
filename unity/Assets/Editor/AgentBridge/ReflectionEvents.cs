using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine.SceneManagement;

namespace AgentBridgeReflection
{
    [InitializeOnLoad]
    internal static class ReflectionEvents
    {
        private const int Capacity = 4096;
        private static readonly List<JObject> Events = new List<JObject>();
        private static readonly HashSet<string> Attached = new HashSet<string>(StringComparer.Ordinal);
        private static long sequence;
        internal static long Sequence => sequence;
        internal static long OldestSequence => Events.Count == 0 ? sequence + 1 : (long)Events[0]["sequence"];

        static ReflectionEvents()
        {
            SceneManager.sceneLoaded += (scene, mode) => Publish("scene.loaded", scene.path, mode.ToString());
        }

        internal static void Publish(string name, string key, string detail)
        {
            Events.Add(new JObject { ["sequence"] = ++sequence, ["name"] = name, ["key"] = key ?? "", ["detail"] = detail ?? "" });
            if (Events.Count > Capacity) Events.RemoveAt(0);
        }

        internal static bool Attach(string typeName, string eventName)
        {
            string identity = typeName + "." + eventName;
            if (Attached.Contains(identity)) return true;
            var type = AppDomain.CurrentDomain.GetAssemblies().Select(a => a.GetType(typeName, false)).FirstOrDefault(x => x != null);
            var evt = type?.GetEvent(eventName, BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static);
            if (evt == null || evt.EventHandlerType != typeof(Action<string, string, string>)) return false;
            evt.AddEventHandler(null, (Action<string, string, string>)Publish);
            Attached.Add(identity);
            return true;
        }

        internal static JObject Read(long after, string name, string key)
        {
            var events = Events.Where(e => (long)e["sequence"] > after &&
                (string.IsNullOrEmpty(name) || (string)e["name"] == name) &&
                (string.IsNullOrEmpty(key) || (string)e["key"] == key)).Select(e => e.DeepClone()).ToArray();
            return new JObject { ["latestSequence"] = sequence, ["oldestSequence"] = Events.Count == 0 ? sequence + 1 : (long)Events[0]["sequence"],
                ["events"] = new JArray(events) };
        }

        internal static JObject Next(long after, string name, string key, string failureName)
        {
            return Events.FirstOrDefault(e => (long)e["sequence"] > after &&
                ((string)e["name"] == name || (!string.IsNullOrEmpty(failureName) && (string)e["name"] == failureName)) &&
                (string.IsNullOrEmpty(key) || (string)e["key"] == key));
        }
    }
}
