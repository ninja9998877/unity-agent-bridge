#if DEVELOPMENT_BUILD || UNITY_EDITOR
using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEngine;

namespace AgentBridgeRuntime
{
    internal static class ReflectionInvoker
    {
        private const BindingFlags Members = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance | BindingFlags.FlattenHierarchy;

        internal static JObject Execute(string type, string member, string operation, string parameters, string parameterTypes, string singleton, string scenePath, int instanceId)
        {
            Type targetType = FindType(type);
            object target = FindTarget(targetType, singleton, scenePath, instanceId);
            object result = ExecuteStep(targetType, target, member, operation, ParseArray(parameters), ParseArray(parameterTypes), new Dictionary<string, object>());
            return new JObject { ["type"] = targetType.FullName, ["member"] = member, ["operation"] = operation, ["result"] = Describe(result) };
        }

        internal static JObject ExecuteChain(string request)
        {
            var document = JObject.Parse(request);
            var steps = document["steps"] as JArray ?? throw new ArgumentException("steps array is required");
            var refs = new Dictionary<string, object>(StringComparer.Ordinal);
            var results = new JArray();
            for (int i = 0; i < steps.Count; i++)
            {
                try
                {
                    var step = steps[i] as JObject ?? throw new ArgumentException("step must be an object");
                    object result = ExecuteOne(step, refs);
                    string member = (string)step["member"];
                    results.Add(new JObject { ["index"] = i + 1, ["member"] = member, ["result"] = Describe(result) });
                }
                catch (Exception error)
                {
                    if (error is TargetInvocationException invocation && invocation.InnerException != null) error = invocation.InnerException;
                    return new JObject { ["ok"] = false, ["failedStep"] = i + 1, ["error"] = error.ToString(), ["steps"] = results };
                }
            }
            return new JObject { ["ok"] = true, ["steps"] = results };
        }

        internal static object ExecuteOne(JObject step, Dictionary<string, object> refs)
        {
            string refName = (string)step["targetRef"];
            object target = null;
            if (!string.IsNullOrEmpty(refName) && !refs.TryGetValue(refName, out target)) throw new InvalidOperationException("targetRef not found: " + refName);
            string typeName = (string)step["type"];
            Type type = string.IsNullOrEmpty(typeName) && target != null ? target.GetType() : FindType(typeName);
            if (!string.IsNullOrEmpty(refName))
            {
                if (target == null || !type.IsInstanceOfType(target)) throw new InvalidOperationException("targetRef type mismatch: " + refName);
                if (step["singleton"] != null || step["scenePath"] != null || step["instanceId"] != null) throw new ArgumentException("targetRef cannot be combined with target selectors");
            }
            else target = FindTarget(type, (string)step["singleton"], (string)step["scenePath"], (int?)step["instanceId"] ?? 0);
            object result = ExecuteStep(type, target, (string)step["member"], (string)step["operation"] ?? "call",
                step["parameters"] as JArray ?? new JArray(), step["parameterTypes"] as JArray ?? new JArray(), refs);
            string saveAs = (string)step["saveAs"];
            if (!string.IsNullOrEmpty(saveAs)) refs[saveAs] = result;
            return result;
        }

        private static object ExecuteStep(Type targetType, object target, string member, string operation, JArray values, JArray types, Dictionary<string, object> refs)
        {
            object result;
            if (operation == "get") result = ReadMember(targetType, target, member);
            else if (operation == "set")
            {
                if (values.Count != 1) throw new ArgumentException("set requires exactly one parameter");
                SetMember(targetType, target, member, values[0], refs);
                result = ReadMember(targetType, target, member);
            }
            else if (operation == "call") result = Call(targetType, target, member, values, types, refs);
            else throw new ArgumentException("operation must be get, set, or call");
            return result;
        }

        private static JArray ParseArray(string value) => string.IsNullOrWhiteSpace(value) ? new JArray() : JArray.Parse(value);
        private static Type FindType(string name)
        {
            if (string.IsNullOrWhiteSpace(name)) throw new ArgumentException("type is required");
            var direct = Type.GetType(name, false);
            if (direct != null) return direct;
            var matches = AppDomain.CurrentDomain.GetAssemblies().Select(a => a.GetType(name, false)).Where(t => t != null).Distinct().ToArray();
            if (matches.Length != 1) throw new InvalidOperationException(matches.Length == 0 ? "type not found: " + name : "type is ambiguous: " + name);
            return matches[0];
        }

        private static object FindTarget(Type type, string singleton, string scenePath, int instanceId)
        {
            if ((!string.IsNullOrEmpty(singleton) ? 1 : 0) + (!string.IsNullOrEmpty(scenePath) ? 1 : 0) + (instanceId != 0 ? 1 : 0) > 1)
                throw new ArgumentException("specify only one target selector");
            object target = null;
            if (instanceId != 0) target = FindObject(instanceId);
            else if (!string.IsNullOrEmpty(scenePath))
            {
                var gameObject = GameObject.Find(scenePath);
                if (!gameObject) throw new InvalidOperationException("scene object not found: " + scenePath);
                target = type == typeof(GameObject) ? (object)gameObject : gameObject.GetComponent(type);
            }
            else if (!string.IsNullOrEmpty(singleton)) target = ReadMember(type, null, singleton);
            else return null;
            if (target == null || !type.IsInstanceOfType(target)) throw new InvalidOperationException("target not found or incompatible with " + type.FullName);
            return target;
        }

        private static UnityEngine.Object FindObject(int instanceId)
        {
            return Resources.FindObjectsOfTypeAll<UnityEngine.Object>().FirstOrDefault(x => x && x.GetInstanceID() == instanceId);
        }

        private static object ReadMember(Type type, object target, string name)
        {
            var field = type.GetField(name, Members);
            if (field != null) return field.GetValue(target);
            var property = type.GetProperty(name, Members);
            if (property == null || property.GetIndexParameters().Length != 0) throw new MissingMemberException(type.FullName, name);
            return property.GetValue(target, null);
        }

        private static void SetMember(Type type, object target, string name, JToken value, Dictionary<string, object> refs)
        {
            var field = type.GetField(name, Members);
            if (field != null) { field.SetValue(target, ConvertValue(value, field.FieldType, refs)); return; }
            var property = type.GetProperty(name, Members);
            if (property == null || property.GetIndexParameters().Length != 0) throw new MissingMemberException(type.FullName, name);
            property.SetValue(target, ConvertValue(value, property.PropertyType, refs), null);
        }

        private static object Call(Type type, object target, string name, JArray values, JArray typeNames, Dictionary<string, object> refs)
        {
            if (typeNames.Count != 0 && typeNames.Count != values.Count) throw new ArgumentException("parameterTypes must match parameters length");
            var candidates = new List<Tuple<MethodInfo, object[]>>();
            foreach (var method in type.GetMethods(Members).Where(m => m.Name == name && !m.ContainsGenericParameters && m.IsStatic == (target == null)))
            {
                var formal = method.GetParameters();
                if (formal.Length != values.Count || formal.Any(p => p.ParameterType.IsByRef)) continue;
                if (typeNames.Count > 0 && formal.Where((p, i) => p.ParameterType != FindType(typeNames[i].ToString())).Any()) continue;
                try { candidates.Add(Tuple.Create(method, formal.Select((p, i) => ConvertValue(values[i], p.ParameterType, refs)).ToArray())); }
                catch (Exception e) when (e is ArgumentException || e is FormatException || e is InvalidCastException || e is Newtonsoft.Json.JsonException || e is OverflowException) { }
            }
            if (candidates.Count != 1) throw new InvalidOperationException(candidates.Count == 0 ? "no matching method: " + name : "ambiguous overload; provide parameterTypes");
            return candidates[0].Item1.Invoke(target, candidates[0].Item2);
        }

        private static object ConvertValue(JToken token, Type type, Dictionary<string, object> refs)
        {
            if (token is JObject reference && reference["ref"] != null)
            {
                string name = reference["ref"].ToString();
                if (!refs.TryGetValue(name, out object resolved) || (resolved != null && !type.IsInstanceOfType(resolved)))
                    throw new ArgumentException("reference not found or incompatible: " + name);
                return resolved;
            }
            if (token.Type == JTokenType.Null)
            {
                if (type.IsValueType && Nullable.GetUnderlyingType(type) == null) throw new ArgumentException("null for value type");
                return null;
            }
            if (typeof(UnityEngine.Object).IsAssignableFrom(type) && token is JObject obj && obj["instanceId"] != null)
            {
                var value = FindObject(obj["instanceId"].Value<int>());
                if (!value || !type.IsInstanceOfType(value)) throw new ArgumentException("object instance not found");
                return value;
            }
            if (type.IsEnum && token.Type == JTokenType.String) return Enum.Parse(type, token.ToString(), true);
            return token.ToObject(type);
        }

        internal static JToken Describe(object value)
        {
            if (value == null) return JValue.CreateNull();
            if (value is UnityEngine.Object unityObject)
                return new JObject { ["type"] = value.GetType().FullName, ["name"] = unityObject.name, ["instanceId"] = unityObject.GetInstanceID() };
            var type = value.GetType();
            if (type.IsPrimitive || type.IsEnum || value is string || value is decimal) return JToken.FromObject(value);
            return new JObject { ["type"] = type.FullName, ["description"] = value.ToString() };
        }
    }
}

#endif
