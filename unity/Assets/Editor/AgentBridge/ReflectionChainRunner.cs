using System;
using System.Collections.Generic;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;

namespace AgentBridgeReflection
{
    internal static class ReflectionChainRunner
    {
        private sealed class Job
        {
            public string id, status = "running", error;
            public JArray steps, results = new JArray();
            public Dictionary<string, object> refs = new Dictionary<string, object>(StringComparer.Ordinal);
            public int index;
            public double waitStarted;
            public long eventCursor;
        }

        private static readonly Dictionary<string, Job> Jobs = new Dictionary<string, Job>(StringComparer.Ordinal);

        internal static JObject Start(string request)
        {
            var document = JObject.Parse(request);
            var steps = document["steps"] as JArray ?? throw new ArgumentException("steps array is required");
            if (steps.Count == 0) throw new ArgumentException("steps array is empty");
            var job = new Job { id = Guid.NewGuid().ToString("N"), steps = steps, eventCursor = ReflectionEvents.Sequence };
            Jobs.Add(job.id, job);
            EditorApplication.update -= Update;
            EditorApplication.update += Update;
            return Status(job.id);
        }

        internal static JObject Status(string id)
        {
            if (!Jobs.TryGetValue(id, out var job)) throw new ArgumentException("job not found: " + id);
            return new JObject { ["jobId"] = job.id, ["status"] = job.status, ["currentStep"] = job.index + 1,
                ["error"] = job.error, ["steps"] = job.results.DeepClone() };
        }

        internal static JObject Cancel(string id)
        {
            if (!Jobs.TryGetValue(id, out var job)) throw new ArgumentException("job not found: " + id);
            if (job.status == "running") job.status = "cancelled";
            return Status(id);
        }

        private static void Update()
        {
            bool active = false;
            foreach (var job in new List<Job>(Jobs.Values))
            {
                if (job.status != "running") continue;
                active = true;
                Advance(job);
            }
            if (!active) EditorApplication.update -= Update;
        }

        private static void Advance(Job job)
        {
            try
            {
                int budget = 16;
                while (job.index < job.steps.Count && budget-- > 0)
                {
                    var step = job.steps[job.index] as JObject ?? throw new ArgumentException("step must be an object");
                    var wait = step["waitFor"] as JObject;
                    var waitEvent = step["waitForEvent"] as JObject;
                    object result;
                    if (waitEvent != null)
                    {
                        if (job.waitStarted == 0) job.waitStarted = EditorApplication.timeSinceStartup;
                        double timeout = (double?)step["timeoutSeconds"] ?? 30;
                        if (timeout <= 0 || timeout > 3600) throw new ArgumentException("timeoutSeconds must be between 0 and 3600");
                        string name = (string)waitEvent["name"];
                        if (string.IsNullOrEmpty(name)) throw new ArgumentException("waitForEvent name is required");
                        string failure = (string)waitEvent["failureName"];
                        if (job.eventCursor < ReflectionEvents.OldestSequence - 1) throw new InvalidOperationException("event history expired");
                        var found = ReflectionEvents.Next(job.eventCursor, name, (string)waitEvent["key"], failure);
                        if (found == null)
                        {
                            if (EditorApplication.timeSinceStartup - job.waitStarted >= timeout) throw new TimeoutException("waitForEvent timed out: " + name);
                            return;
                        }
                        job.eventCursor = (long)found["sequence"];
                        if (!string.IsNullOrEmpty(failure) && (string)found["name"] == failure)
                            throw new InvalidOperationException("failure event: " + found.ToString(Newtonsoft.Json.Formatting.None));
                        job.waitStarted = 0;
                        job.results.Add(new JObject { ["index"] = job.index + 1, ["event"] = found.DeepClone() });
                        job.index++;
                        continue;
                    }
                    if (wait != null)
                    {
                        if (job.waitStarted == 0) job.waitStarted = EditorApplication.timeSinceStartup;
                        double timeout = (double?)step["timeoutSeconds"] ?? 30;
                        if (timeout <= 0 || timeout > 3600) throw new ArgumentException("timeoutSeconds must be between 0 and 3600");
                        if (((string)wait["operation"] ?? "get") != "get") throw new ArgumentException("waitFor supports get operations");
                        var read = (JObject)wait.DeepClone(); read["operation"] = "get";
                        result = ReflectionInvoker.ExecuteOne(read, job.refs);
                        bool ready = (bool?)wait["notNull"] == true ? result != null :
                            JToken.DeepEquals(ReflectionInvoker.Describe(result), wait["equals"] ?? JValue.CreateNull());
                        if (!ready)
                        {
                            if (EditorApplication.timeSinceStartup - job.waitStarted >= timeout) throw new TimeoutException("waitFor timed out");
                            return;
                        }
                        job.waitStarted = 0;
                    }
                    else result = ReflectionInvoker.ExecuteOne(step, job.refs);
                    job.results.Add(new JObject { ["index"] = job.index + 1, ["result"] = ReflectionInvoker.Describe(result) });
                    job.index++;
                }
                if (job.index == job.steps.Count) job.status = "completed";
            }
            catch (Exception error)
            {
                if (error is TargetInvocationException invocation && invocation.InnerException != null) error = invocation.InnerException;
                job.error = error.ToString();
                job.status = "failed";
            }
        }
    }
}
