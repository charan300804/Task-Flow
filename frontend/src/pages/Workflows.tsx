import React, { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  GitBranch,
  Plus,
  Trash2,
  Play,
  ArrowRight,
  Sparkles,
  AlertCircle,
  CheckCircle2,
  Layers,
} from 'lucide-react';
import { workflowsApi } from '../services/api';
import { JobType, WorkflowNodeCreate, WorkflowResponse } from '../types';
import { StatusBadge } from '../components/StatusBadge';

const ML_PIPELINE_PRESET: { name: string; nodes: WorkflowNodeCreate[] } = {
  name: 'ML Housing Pipeline (Preprocess -> Train -> Inference)',
  nodes: [
    {
      node_id: 'preprocessing',
      step_name: '1. Data Preprocessing',
      job_type: 'DATA_PROCESSING',
      priority: 8,
      payload: { items_count: 5000, stage: 'preprocessing' },
      depends_on: [],
    },
    {
      node_id: 'training',
      step_name: '2. Model Training',
      job_type: 'ML_PREDICTION',
      priority: 8,
      payload: { dataset_size: 1200, num_trees: 50, model: 'RandomForestRegressor', stage: 'training' },
      depends_on: ['preprocessing'],
    },
    {
      node_id: 'inference',
      step_name: '3. Batch Inference & Scoring',
      job_type: 'PYTHON_TASK',
      priority: 7,
      payload: { limit: 15000, stage: 'inference' },
      depends_on: ['training'],
    },
  ],
};

export const Workflows: React.FC<{ refreshTrigger: number }> = ({ refreshTrigger }) => {
  const [workflows, setWorkflows] = useState<WorkflowResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [workflowName, setWorkflowName] = useState<string>(ML_PIPELINE_PRESET.name);
  const [nodes, setNodes] = useState<WorkflowNodeCreate[]>(ML_PIPELINE_PRESET.nodes);

  const fetchWorkflows = async () => {
    try {
      const data = await workflowsApi.getWorkflows();
      setWorkflows(data || []);
    } catch (e) {
      console.error('Failed to load workflows:', e);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchWorkflows();
  }, [refreshTrigger]);

  const handleLoadPreset = () => {
    setWorkflowName(ML_PIPELINE_PRESET.name);
    setNodes(JSON.parse(JSON.stringify(ML_PIPELINE_PRESET.nodes)));
    setError(null);
  };

  const handleAddNode = () => {
    const idx = nodes.length + 1;
    const prevId = nodes.length > 0 ? nodes[nodes.length - 1].node_id : null;
    setNodes([
      ...nodes,
      {
        node_id: `stage_${idx}`,
        step_name: `Stage ${idx}`,
        job_type: 'GENERIC',
        priority: 5,
        payload: { duration_seconds: 2 },
        depends_on: prevId ? [prevId] : [],
      },
    ]);
  };

  const handleRemoveNode = (nodeId: string) => {
    setNodes(
      nodes
        .filter((n) => n.node_id !== nodeId)
        .map((n) => ({
          ...n,
          depends_on: n.depends_on.filter((d) => d !== nodeId),
        }))
    );
  };

  const handleToggleDep = (targetNodeId: string, depId: string) => {
    setNodes(
      nodes.map((n) => {
        if (n.node_id !== targetNodeId) return n;
        const exists = n.depends_on.includes(depId);
        return {
          ...n,
          depends_on: exists ? n.depends_on.filter((d) => d !== depId) : [...n.depends_on, depId],
        };
      })
    );
  };

  const handleLaunchWorkflow = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await workflowsApi.createWorkflow({ name: workflowName || undefined, nodes });
      await fetchWorkflows();
    } catch (err: any) {
      setError(err.response?.data?.detail || 'Failed to launch DAG workflow.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4">
        <div>
          <h2 className="text-xl font-bold text-white tracking-tight flex items-center space-x-2">
            <GitBranch className="w-5 h-5 text-indigo-400" />
            <span>DAG Workflows &amp; ML Pipelines</span>
          </h2>
          <p className="text-xs text-slate-400">
            Chain parent-to-child jobs with cycle validation; downstream stages trigger only when all upstream jobs succeed
          </p>
        </div>
        <button
          type="button"
          onClick={handleLoadPreset}
          className="flex items-center space-x-2 px-3 py-2 rounded-lg bg-indigo-600/20 hover:bg-indigo-600/30 border border-indigo-500/30 text-indigo-300 text-xs font-medium transition-colors"
        >
          <Sparkles className="w-4 h-4" />
          <span>Reset ML Pipeline Preset</span>
        </button>
      </div>

      {/* DAG Pipeline Builder */}
      <form
        onSubmit={handleLaunchWorkflow}
        className="p-5 rounded-2xl bg-dark-800/80 border border-dark-700/80 space-y-4"
      >
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
          <div className="flex-1">
            <label className="block text-xs text-slate-400 mb-1">Workflow Pipeline Name</label>
            <input
              type="text"
              value={workflowName}
              onChange={(e) => setWorkflowName(e.target.value)}
              placeholder="e.g., ML Training Pipeline"
              className="w-full bg-dark-900 border border-dark-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-indigo-500"
            />
          </div>
          <div className="flex items-end space-x-2 pt-4 md:pt-0">
            <button
              type="button"
              onClick={handleAddNode}
              className="flex items-center space-x-1.5 px-3 py-2 bg-dark-700 hover:bg-dark-600 text-slate-200 rounded-lg text-xs font-medium transition-colors"
            >
              <Plus className="w-4 h-4" />
              <span>Add Stage</span>
            </button>
            <button
              type="submit"
              disabled={submitting || nodes.length === 0}
              className="flex items-center space-x-1.5 px-4 py-2 bg-indigo-600 hover:bg-indigo-500 disabled:opacity-50 text-white rounded-lg text-xs font-medium transition-all shadow-lg shadow-indigo-600/25"
            >
              <Play className="w-3.5 h-3.5" />
              <span>{submitting ? 'Launching...' : 'Launch DAG Pipeline'}</span>
            </button>
          </div>
        </div>

        {error && (
          <div className="p-3 rounded-xl bg-rose-500/10 border border-rose-500/30 text-rose-400 text-xs flex items-center space-x-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        {/* Stage Cards */}
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          {nodes.map((node, index) => (
            <div
              key={node.node_id}
              className="p-4 rounded-xl bg-dark-900/70 border border-dark-700 space-y-3 relative"
            >
              <div className="flex items-center justify-between">
                <span className="text-xs font-mono font-bold text-indigo-400">
                  Stage #{index + 1} ({node.node_id})
                </span>
                {nodes.length > 1 && (
                  <button
                    type="button"
                    onClick={() => handleRemoveNode(node.node_id)}
                    className="text-slate-500 hover:text-rose-400 p-1"
                    title="Remove stage"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                )}
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">Stage Label</label>
                <input
                  type="text"
                  value={node.step_name || ''}
                  onChange={(e) =>
                    setNodes(
                      nodes.map((n) =>
                        n.node_id === node.node_id ? { ...n, step_name: e.target.value } : n
                      )
                    )
                  }
                  className="w-full bg-dark-800 border border-dark-700 rounded-lg px-2.5 py-1.5 text-xs text-white"
                />
              </div>

              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="block text-[11px] text-slate-400 mb-1">Job Type</label>
                  <select
                    value={node.job_type}
                    onChange={(e) =>
                      setNodes(
                        nodes.map((n) =>
                          n.node_id === node.node_id
                            ? { ...n, job_type: e.target.value as JobType }
                            : n
                        )
                      )
                    }
                    className="w-full bg-dark-800 border border-dark-700 rounded-lg px-2 py-1.5 text-xs text-white"
                  >
                    <option value="DATA_PROCESSING">DATA_PROCESSING</option>
                    <option value="ML_PREDICTION">ML_PREDICTION</option>
                    <option value="PYTHON_TASK">PYTHON_TASK</option>
                    <option value="GENERIC">GENERIC</option>
                  </select>
                </div>
                <div>
                  <label className="block text-[11px] text-slate-400 mb-1">Priority</label>
                  <input
                    type="number"
                    min={1}
                    max={10}
                    value={node.priority ?? 5}
                    onChange={(e) =>
                      setNodes(
                        nodes.map((n) =>
                          n.node_id === node.node_id
                            ? { ...n, priority: Number(e.target.value) }
                            : n
                        )
                      )
                    }
                    className="w-full bg-dark-800 border border-dark-700 rounded-lg px-2 py-1.5 text-xs text-white"
                  />
                </div>
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">Depends On (Upstream)</label>
                <div className="flex flex-wrap gap-1.5">
                  {nodes
                    .filter((other) => other.node_id !== node.node_id)
                    .map((other) => {
                      const active = node.depends_on.includes(other.node_id);
                      return (
                        <button
                          key={other.node_id}
                          type="button"
                          onClick={() => handleToggleDep(node.node_id, other.node_id)}
                          className={`px-2 py-0.5 rounded text-[11px] font-mono border transition-colors ${
                            active
                              ? 'bg-indigo-600/20 border-indigo-500 text-indigo-300'
                              : 'bg-dark-800 border-dark-700 text-slate-500 hover:text-slate-300'
                          }`}
                        >
                          {other.node_id}
                        </button>
                      );
                    })}
                  {nodes.length <= 1 && (
                    <span className="text-[11px] text-slate-500">Root stage (no upstream)</span>
                  )}
                </div>
              </div>
            </div>
          ))}
        </div>
      </form>

      {/* Active & Historical DAG Runs */}
      <div className="space-y-4">
        <h3 className="text-sm font-bold text-white uppercase tracking-wider flex items-center space-x-2">
          <Layers className="w-4 h-4 text-indigo-400" />
          <span>Executed Workflow DAG Runs ({workflows.length})</span>
        </h3>

        {loading ? (
          <div className="py-10 text-center text-xs text-slate-500">Loading DAG workflows...</div>
        ) : workflows.length === 0 ? (
          <div className="p-10 rounded-2xl bg-dark-800/80 border border-dark-700 text-center space-y-2">
            <CheckCircle2 className="w-8 h-8 text-indigo-400 mx-auto opacity-80" />
            <h4 className="text-sm font-bold text-white">No DAG Workflows Launched Yet</h4>
            <p className="text-xs text-slate-400">
              Use the pipeline builder above to launch a multi-stage workflow.
            </p>
          </div>
        ) : (
          workflows.map((wf) => (
            <div
              key={wf.workflow_id}
              className="p-5 rounded-2xl bg-dark-800/80 border border-dark-700/80 space-y-4"
            >
              <div className="flex flex-col md:flex-row md:items-center justify-between gap-2">
                <div>
                  <div className="flex items-center space-x-3">
                    <span className="font-bold text-white text-sm">
                      {wf.name || `Workflow ${wf.workflow_id.slice(0, 8)}`}
                    </span>
                    <StatusBadge status={wf.status} />
                  </div>
                  <div className="text-[11px] font-mono text-slate-400 mt-1">
                    ID: {wf.workflow_id} • {wf.completed_jobs}/{wf.total_jobs} stages succeeded
                    {wf.failed_jobs > 0 ? ` • ${wf.failed_jobs} failed/blocked` : ''}
                  </div>
                </div>
                <div className="text-xs text-slate-400 font-mono">
                  {new Date(wf.created_at).toLocaleString()}
                </div>
              </div>

              {/* Pipeline Stage Visualization */}
              <div className="flex flex-wrap items-center gap-3">
                {wf.jobs.map((job, idx) => (
                  <React.Fragment key={job.id}>
                    <Link
                      to={`/jobs/${job.id}`}
                      className="p-3 rounded-xl bg-dark-900/70 border border-dark-700 hover:border-indigo-500/50 transition-all min-w-[200px] space-y-1.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-bold text-white truncate">
                          {job.step_name || job.job_type}
                        </span>
                        <StatusBadge status={job.status} />
                      </div>
                      <div className="text-[11px] font-mono text-slate-400 flex items-center justify-between">
                        <span>{job.job_type}</span>
                        <span>P{job.priority}</span>
                      </div>
                      <div className="text-[10px] font-mono text-slate-500">
                        {job.id.slice(0, 12)}...
                      </div>
                    </Link>
                    {idx < wf.jobs.length - 1 && (
                      <ArrowRight className="w-4 h-4 text-slate-500 shrink-0" />
                    )}
                  </React.Fragment>
                ))}
              </div>
            </div>
          ))
        )}
      </div>
    </div>
  );
};
